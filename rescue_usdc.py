"""Спасение USDC (Arbitrum) со взломанного кошелька без отправки на него ETH.

Как это работает:
  1. Ключ взломанного кошелька только подписывает permit (EIP-2612) офлайн:
     разрешение чистому кошельку забрать USDC. Газ на подпись не нужен.
  2. Чистый кошелёк отправляет этот permit в контракт USDC и сам платит газ.
  3. Скрипт следит за балансом USDC на взломанном кошельке и, как только туда
     что-то приходит (например, вывод с биржи), сразу забирает это на чистый
     кошелёк через transferFrom.

Где запускать: лучше на сервере (VPS), внутри tmux. Скрипт должен работать без
перерыва, пока идёт вывод с биржи, а на заражённом компьютере ключи вводить нельзя.
Установка на Ubuntu описана в README.

Запуск:
  pip install eth-account                # на сервере: python3 -m venv venv && venv/bin/pip install eth-account
  python rescue_usdc.py                  # всё по шагам: проверка -> permit -> ожидание
  python rescue_usdc.py check            # только посмотреть балансы и разрешение
  python rescue_usdc.py --rpc <url>      # свой RPC Arbitrum (Alchemy, Infura и т.п.)

Безопасность:
  - Ключи вводятся скрытым вводом, нигде не сохраняются и не печатаются.
  - Ключи используются только для локальной подписи. Наружу уходят только
    запросы к RPC: чтение данных и уже подписанные транзакции.
  - Единственный зашитый адрес — контракт нативного USDC в Arbitrum (USDC ниже).
    Адрес, куда уходят деньги, вычисляется из ключа чистого кошелька.
"""

import argparse
import getpass
import json
import os
import sys
import time
import urllib.request

from eth_account import Account
from eth_account.messages import encode_typed_data
from eth_utils import to_checksum_address

CHAIN_ID = 42161  # Arbitrum One
USDC = to_checksum_address("0xaf88d065e77c8cC2239327C5EDb3A432268e5831")  # нативный USDC в Arbitrum
MAX = 2**256 - 1

# Селекторы функций контракта USDC
SEL_BALANCE = "70a08231"  # balanceOf(address)
SEL_NONCES = "7ecebe00"  # nonces(address) — nonce для permit
SEL_ALLOWANCE = "dd62ed3e"  # allowance(owner, spender)
SEL_NAME = "06fdde03"  # name()
SEL_VERSION = "54fd4d50"  # version()
SEL_PERMIT = "d505accf"  # permit(owner, spender, value, deadline, v, r, s)
SEL_TRANSFER_FROM = "23b872dd"  # transferFrom(from, to, amount)


class Rpc:
    """Минимальный JSON-RPC клиент. Ходит только на указанный RPC."""

    def __init__(self, url: str):
        self.url = url
        self.n = 0

    def call(self, method: str, params: list):
        self.n += 1
        body = json.dumps({"jsonrpc": "2.0", "id": self.n, "method": method, "params": params})
        req = urllib.request.Request(
            self.url,
            body.encode(),
            {"Content-Type": "application/json", "User-Agent": "Mozilla/5.0"},
            method="POST",
        )
        with urllib.request.urlopen(req, timeout=15) as r:
            res = json.loads(r.read())
        if "error" in res:
            raise RuntimeError(f"{method}: {res['error']}")
        return res["result"]

    def eth_call(self, data: str) -> str:
        return self.call("eth_call", [{"to": USDC, "data": "0x" + data}, "latest"])


def word(x) -> str:
    """Адрес или число -> 32-байтное слово ABI (hex без 0x)."""
    if isinstance(x, str):
        return x.lower().removeprefix("0x").rjust(64, "0")
    return format(x, "x").rjust(64, "0")


def uint(hexstr: str) -> int:
    return int(hexstr, 16) if hexstr not in ("0x", "") else 0


def decode_string(hexstr: str) -> str:
    raw = bytes.fromhex(hexstr[2:])
    length = int.from_bytes(raw[32:64], "big")
    return raw[64 : 64 + length].decode()


def usdc(x: int) -> str:
    return f"{x / 1e6:,.6f}"


def ask_key(prompt: str) -> str:
    key = getpass.getpass(prompt + " (ввод скрыт): ").strip()
    if not key:
        sys.exit("пустой ключ")
    return key


def load_keys():
    safe = Account.from_key(ask_key("Приватник ЧИСТОГО кошелька"))
    victim = Account.from_key(ask_key("Приватник ВЗЛОМАННОГО кошелька"))
    if safe.address == victim.address:
        sys.exit("чистый и взломанный кошелёк совпадают")
    return safe, victim


def state(rpc: Rpc, safe, victim) -> dict:
    return {
        "victim_usdc": uint(rpc.eth_call(SEL_BALANCE + word(victim.address))),
        "safe_usdc": uint(rpc.eth_call(SEL_BALANCE + word(safe.address))),
        "permit_nonce": uint(rpc.eth_call(SEL_NONCES + word(victim.address))),
        "allowance": uint(rpc.eth_call(SEL_ALLOWANCE + word(victim.address) + word(safe.address))),
        "safe_eth": uint(rpc.call("eth_getBalance", [safe.address, "latest"])),
        "victim_eth": uint(rpc.call("eth_getBalance", [victim.address, "latest"])),
    }


def print_state(st: dict, safe, victim) -> None:
    print(f"взломанный {victim.address}  USDC {usdc(st['victim_usdc'])}  ETH {st['victim_eth'] / 1e18:.8f}")
    print(f"чистый     {safe.address}  USDC {usdc(st['safe_usdc'])}  ETH {st['safe_eth'] / 1e18:.6f}")
    allow = "MAX" if st["allowance"] == MAX else usdc(st["allowance"])
    print(f"nonce permit {st['permit_nonce']}  разрешение взломанный->чистый: {allow}")


def send(rpc: Rpc, safe, data: str, gas: int | None = None) -> str:
    """Подписать и отправить транзакцию в контракт USDC от чистого кошелька."""
    tx = {"from": safe.address, "to": USDC, "data": "0x" + data}
    if gas is None:
        gas = int(uint(rpc.call("eth_estimateGas", [tx])) * 1.5) + 20_000
    base = uint(rpc.call("eth_gasPrice", []))
    signed = safe.sign_transaction(
        {
            "chainId": CHAIN_ID,
            "nonce": uint(rpc.call("eth_getTransactionCount", [safe.address, "pending"])),
            "to": USDC,
            "data": "0x" + data,
            "value": 0,
            "gas": gas,
            "maxFeePerGas": base * 3,
            "maxPriorityFeePerGas": 0,
            "type": 2,
        }
    )
    return rpc.call("eth_sendRawTransaction", ["0x" + bytes(signed.raw_transaction).hex()])


def wait_receipt(rpc: Rpc, tx_hash: str, timeout: float = 60) -> dict:
    end = time.time() + timeout
    while time.time() < end:
        rec = rpc.call("eth_getTransactionReceipt", [tx_hash])
        if rec:
            return rec
        time.sleep(0.3)
    raise RuntimeError(f"нет квитанции для {tx_hash} за {timeout} с")


def cmd_permit(rpc: Rpc, safe, victim, days: int) -> None:
    st = state(rpc, safe, victim)
    if st["allowance"] == MAX:
        print("разрешение уже MAX, permit не нужен")
        return
    if st["safe_eth"] == 0:
        sys.exit("на чистом кошельке нет ETH в Arbitrum для газа")
    name = decode_string(rpc.eth_call(SEL_NAME))
    version = decode_string(rpc.eth_call(SEL_VERSION))
    deadline = int(time.time()) + days * 86400
    typed = {
        "types": {
            "EIP712Domain": [
                {"name": "name", "type": "string"},
                {"name": "version", "type": "string"},
                {"name": "chainId", "type": "uint256"},
                {"name": "verifyingContract", "type": "address"},
            ],
            "Permit": [
                {"name": "owner", "type": "address"},
                {"name": "spender", "type": "address"},
                {"name": "value", "type": "uint256"},
                {"name": "nonce", "type": "uint256"},
                {"name": "deadline", "type": "uint256"},
            ],
        },
        "primaryType": "Permit",
        "domain": {"name": name, "version": version, "chainId": CHAIN_ID, "verifyingContract": USDC},
        "message": {
            "owner": victim.address,  # взломанный кошелёк
            "spender": safe.address,  # чистый кошелёк — только он сможет забрать USDC
            "value": MAX,
            "nonce": st["permit_nonce"],
            "deadline": deadline,
        },
    }
    sig = victim.sign_message(encode_typed_data(full_message=typed))  # локальная подпись
    data = (
        SEL_PERMIT
        + word(victim.address)
        + word(safe.address)
        + word(MAX)
        + word(deadline)
        + word(sig.v)
        + word(sig.r)
        + word(sig.s)
    )
    print(f"отправляю permit (nonce {st['permit_nonce']}, срок {days} дн.)...")
    tx = send(rpc, safe, data)
    rec = wait_receipt(rpc, tx)
    print(f"permit tx {tx} статус {uint(rec['status'])}")
    st = state(rpc, safe, victim)
    print_state(st, safe, victim)
    if st["allowance"] != MAX:
        sys.exit("разрешение не записалось: НЕ выводите с биржи")
    print("OK: разрешение записано.")


def cmd_watch(rpc: Rpc, safe, victim, poll: float) -> None:
    st = state(rpc, safe, victim)
    if st["allowance"] == 0:
        sys.exit("нет разрешения взломанный->чистый: сначала нужен permit")
    print(f"слежу за USDC на взломанном кошельке каждые {poll} с; Ctrl+C для выхода")
    while True:
        try:
            bal = uint(rpc.eth_call(SEL_BALANCE + word(victim.address)))
        except Exception as e:  # сбой сети: продолжаем следить
            print(f"ошибка RPC: {e}")
            time.sleep(1)
            continue
        if bal > 0:
            t0 = time.time()
            data = SEL_TRANSFER_FROM + word(victim.address) + word(safe.address) + word(bal)
            try:
                tx = send(rpc, safe, data, gas=150_000)
                print(f"{time.strftime('%H:%M:%S')} пришло {usdc(bal)} USDC -> transferFrom {tx}")
                rec = wait_receipt(rpc, tx)
                ok = uint(rec["status"]) == 1
                print(f"статус {'OK' if ok else 'ОШИБКА'} за {time.time() - t0:.2f} с")
            except Exception as e:
                print(f"ошибка перевода: {e}")
            print_state(state(rpc, safe, victim), safe, victim)
        time.sleep(poll)


def main():
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("command", choices=["run", "check"], nargs="?", default="run")
    p.add_argument("--rpc", default=os.environ.get("ARB_RPC", "https://arb1.arbitrum.io/rpc"))
    p.add_argument("--days", type=int, default=7, help="срок действия permit, дней")
    p.add_argument("--poll", type=float, default=0.25, help="интервал проверки баланса, секунд")
    args = p.parse_args()
    safe, victim = load_keys()
    rpc = Rpc(args.rpc)
    print_state(state(rpc, safe, victim), safe, victim)
    if args.command == "check":
        return
    print("\nПроверь адреса выше: взломанный и чистый.")
    if input("Отправить permit (газ платит чистый кошелёк)? [y/N] ").strip().lower() != "y":
        sys.exit("отменено")
    cmd_permit(rpc, safe, victim, args.days)
    print("\n>>> ТЕПЕРЬ выводи с биржи. Сначала небольшую сумму на пробу. Ctrl+C для выхода.\n")
    cmd_watch(rpc, safe, victim, args.poll)


if __name__ == "__main__":
    main()
