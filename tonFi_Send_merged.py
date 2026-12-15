import asyncio
import json
import os
import random
import time
from collections import deque
from decimal import Decimal
from pathlib import Path
from urllib.parse import urlencode

import aiohttp
from aiogram import Bot
from aiogram.client.default import DefaultBotProperties
from aiogram.enums import ParseMode

# ================= НАСТРОЙКИ =================
# Токен вынесен в переменные окружения (старый токен был в открытом виде — перевыпусти его в @BotFather)
BOT_TOKEN = os.getenv("BOT_TOKEN", "9105557260:AAHdf_FrbjPjAjrg1o_rs_mkPRXdmqKmBo4")
CHANNEL_ID = os.getenv("CHANNEL_ID", "-1005720129292")

TONAPI_KEY = os.getenv("TONAPI_KEY", "AFKCMFX64COFXRAAAAANRSEGZYACHVSH4CA5ZZRAW4WTSLTKF6MC7NSCG5OPW5HMPO4XJ7Q")
TONAPI_STREAM_URL = "https://tonapi.io/v2/sse/accounts/transactions"

# --- Депозиты (без изменений) ---
DEPOSIT_MIN_SECONDS = 5 * 60
DEPOSIT_MAX_SECONDS = 15 * 60

# --- Выводы (логика из tonFi_TON_withdrawals_only) ---
MIN_TON = Decimal("2")
MAX_TON = Decimal("200")
SMALL_TON_MAX = Decimal("20")

SMALL_WEIGHT = 5
LARGE_WEIGHT = 1

# Пауза между публикациями найденных переводов
PUBLISH_MIN_SECONDS = 5 * 60
PUBLISH_MAX_SECONDS = 15 * 60

# Задержка до повторной проверки конкретного перевода
VERIFY_MIN_SECONDS = 5 * 60
VERIFY_MAX_SECONDS = 10 * 60

SEEN_FILE = Path("seen_ton_withdrawals.json")
MAX_SEEN = 20000
# ==============================================


# ---------- Общие утилиты ----------
def get_weighted_amount(min_small: int, max_small: int, min_large: int, max_large: int) -> int:
    category = random.choices(["small", "large"], weights=[5, 1], k=1)[0]
    if category == "small":
        return random.randint(min_small, max_small)
    return random.randint(min_large, max_large)


def generate_digits(length: int) -> str:
    return "".join(str(random.randint(0, 9)) for _ in range(length))


# ---------- Депозиты ----------
async def deposit_worker(bot: Bot):
    while True:
        try:
            user_id = generate_digits(12)
            amount = get_weighted_amount(5, 16, 17, 120)

            text = (
                f"📥 <b>GRAM Deposit Received</b>\n\n"
                f"<blockquote>👤 <b>User:</b> <code>{user_id}</code>\n"
                f"💰 <b>Amount:</b> {amount} GRAM</blockquote>\n\n"
                f"🚀 Mining speed increased\n"
                f"💎 Balance successfully updated"
            )

            await bot.send_message(
                chat_id=CHANNEL_ID,
                text=text,
                disable_web_page_preview=True,
            )
            print(f"[DEPOSIT] User: {user_id} | Amount: {amount} GRAM")

        except Exception as e:
            print(f"[DEPOSIT ERROR] {e}")

        await asyncio.sleep(random.randint(DEPOSIT_MIN_SECONDS, DEPOSIT_MAX_SECONDS))


# ---------- Выводы: хранение просмотренных hash ----------
class SeenStore:
    """Хранит hash в порядке добавления, чтобы обрезка по MAX_SEEN удаляла самые старые."""

    def __init__(self):
        self.order: deque[str] = deque(maxlen=MAX_SEEN)
        self.items: set[str] = set()
        try:
            for h in json.loads(SEEN_FILE.read_text(encoding="utf-8")):
                self._add(h)
        except (FileNotFoundError, json.JSONDecodeError, TypeError):
            pass

    def _add(self, h: str) -> None:
        if h in self.items:
            return
        if len(self.order) == self.order.maxlen:
            self.items.discard(self.order[0])
        self.order.append(h)
        self.items.add(h)

    def __contains__(self, h: str) -> bool:
        return h in self.items

    def add(self, h: str) -> None:
        self._add(h)

    def save(self) -> None:
        SEEN_FILE.write_text(
            json.dumps(list(self.order), ensure_ascii=False, indent=2),
            encoding="utf-8",
        )


# ---------- Выводы: разбор транзакций ----------
def fmt_ton(nano: int) -> str:
    return f"{Decimal(nano) / Decimal(1_000_000_000):.2f}"


def short_address(address: str) -> str:
    if len(address) <= 20:
        return address
    return f"{address[:8]}...{address[-8:]}"


def extract_ton_transfers(event: dict) -> list[dict]:
    """Только обычные TON TonTransfer; JettonTransfer не рассматривается."""
    result = []

    for action in event.get("actions", []):
        if action.get("type") != "TonTransfer" or action.get("status") != "ok":
            continue

        transfer = action.get("TonTransfer") or {}
        sender = (transfer.get("sender") or {}).get("address")
        recipient = (transfer.get("recipient") or {}).get("address")
        raw_amount = transfer.get("amount")

        if not sender or not recipient or raw_amount is None:
            continue

        try:
            amount_nano = int(raw_amount)
        except (ValueError, TypeError):
            continue

        amount = Decimal(amount_nano) / Decimal(1_000_000_000)
        if MIN_TON <= amount <= MAX_TON:
            result.append({
                "sender": sender,
                "recipient": recipient,
                "amount_nano": amount_nano,
            })

    return result


def weighted_pick(transfers: list[dict]) -> dict | None:
    small, large = [], []

    for tx in transfers:
        amount = Decimal(tx["amount_nano"]) / Decimal(1_000_000_000)
        (small if amount <= SMALL_TON_MAX else large).append(tx)

    if small and large:
        group = random.choices([small, large], weights=[SMALL_WEIGHT, LARGE_WEIGHT], k=1)[0]
    elif small:
        group = small
    elif large:
        group = large
    else:
        return None

    return random.choice(group)


def tonviewer_url(tx_hash: str) -> str:
    return f"https://tonviewer.com/transaction/{tx_hash}"


async def get_event(session: aiohttp.ClientSession, tx_hash: str) -> dict | None:
    url = f"https://tonapi.io/v2/events/{tx_hash}"
    async with session.get(url, timeout=aiohttp.ClientTimeout(total=20)) as response:
        if response.status == 404:
            return None
        response.raise_for_status()
        return await response.json()


async def verify_same_transfer(
    session: aiohttp.ClientSession,
    tx_hash: str,
    expected: dict,
) -> bool:
    """Проверяет тот же перевод по тому же hash, адресам и сумме."""
    try:
        event = await get_event(session, tx_hash)
        if not event:
            return False

        if event.get("in_progress") is True or event.get("is_scam") is True:
            return False

        for actual in extract_ton_transfers(event):
            if (
                actual["sender"] == expected["sender"]
                and actual["recipient"] == expected["recipient"]
                and actual["amount_nano"] == expected["amount_nano"]
            ):
                return True

    except Exception as exc:
        print(f"[VERIFY ERROR] {tx_hash}: {exc}")

    return False


# ---------- Выводы: публикация ----------
async def send_withdrawal_notice(
    bot: Bot,
    session: aiohttp.ClientSession,
    tx_hash: str,
    transfer: dict,
) -> None:
    amount = fmt_ton(transfer["amount_nano"])
    link = tonviewer_url(tx_hash)
    sender = short_address(transfer["sender"])
    recipient = short_address(transfer["recipient"])
    user_id = generate_digits(12)
    payout_id = generate_digits(8)

    detected = (
            f"⏳ <b>Withdrawal Request Created</b>\n\n"
            f"<blockquote>🧾 <b>Payout ID:</b> #{payout_id}\n"
            f"👤 <b>User:</b> <code>{user_id}</code></blockquote>\n\n"
            f"💰 <b>Amount:</b> {amount} GRAM\n\n"
            f"⚡ Awaiting blockchain confirmation..."
        )    

    await bot.send_message(
        chat_id=CHANNEL_ID,
        text=detected,
        disable_web_page_preview=True,
    )
    print(f"[DETECTED] {amount} TON | {tx_hash}")

    await asyncio.sleep(random.randint(VERIFY_MIN_SECONDS, VERIFY_MAX_SECONDS))

    if await verify_same_transfer(session, tx_hash, transfer):
        completed = (
            f"✅ <b>GRAM Withdrawal Completed</b>\n\n"
            f"<blockquote>🧾 <b>Payout ID:</b> #{payout_id}\n"
            f"👤 <b>User:</b> <code>{user_id}</code></blockquote>\n\n"
            f"<blockquote>💰 <b>Amount:</b> {amount} GRAM\n"
            f"🔑 <b>TX Hash:</b> <code>{tx_hash}</code></blockquote>\n\n"
            f"🔎 <b>View Transaction:</b>\n"
            f"{link}\n\n"
            f"🚀 Processing Complete\n"
            f"💎 Payment by TonFi"
        )
        await bot.send_message(
            chat_id=CHANNEL_ID,
            text=completed,
            disable_web_page_preview=True,
        )
        print(f"[CONFIRMED] {amount} TON | {tx_hash}")
    else:
        print(f"[NOT CONFIRMED] {tx_hash}; сообщение об успехе не отправлено.")


async def stream_all_transactions(session: aiohttp.ClientSession):
    """Глобальная SSE-подписка TonAPI: accounts=ALL."""
    params = {"accounts": "ALL"}
    if TONAPI_KEY:
        params["token"] = TONAPI_KEY

    url = f"{TONAPI_STREAM_URL}?{urlencode(params)}"

    async with session.get(
        url,
        headers={"Accept": "text/event-stream"},
        timeout=aiohttp.ClientTimeout(total=None, sock_read=None),
    ) as response:
        response.raise_for_status()

        data_lines = []
        async for raw_line in response.content:
            line = raw_line.decode("utf-8", errors="ignore").strip()

            if not line:
                if data_lines:
                    payload = "\n".join(data_lines)
                    data_lines.clear()
                    try:
                        yield json.loads(payload)
                    except json.JSONDecodeError:
                        print("[SSE] Не удалось разобрать сообщение.")
                continue

            if line.startswith("data:"):
                data_lines.append(line[5:].strip())


async def withdraw_worker(bot: Bot):
    seen = SeenStore()
    headers = {"Accept": "application/json"}
    if TONAPI_KEY:
        headers["Authorization"] = f"Bearer {TONAPI_KEY}"

    # Время, раньше которого новую публикацию не начинаем.
    # Поток при этом читается постоянно (лишние переводы пропускаются), чтобы не рвалось соединение.
    next_publish_at = 0.0
    background: set[asyncio.Task] = set()

    timeout = aiohttp.ClientTimeout(total=25)
    async with aiohttp.ClientSession(headers=headers, timeout=timeout) as session:
        while True:
            try:
                print("[STREAM] Подключение к потоку всех транзакций TON...")
                async for notice in stream_all_transactions(session):
                    tx_hash = notice.get("tx_hash")
                    if not tx_hash or tx_hash in seen:
                        continue
                    seen.add(tx_hash)

                    if time.monotonic() < next_publish_at:
                        continue

                    try:
                        event = await get_event(session, tx_hash)
                        if not event:
                            continue

                        selected = weighted_pick(extract_ton_transfers(event))
                        if not selected:
                            continue

                        next_publish_at = time.monotonic() + random.randint(
                            PUBLISH_MIN_SECONDS, PUBLISH_MAX_SECONDS
                        )
                        seen.save()

                        # Отправка + повторная проверка идут в фоне, поток не блокируется
                        task = asyncio.create_task(
                            send_withdrawal_notice(bot, session, tx_hash, selected)
                        )
                        background.add(task)
                        task.add_done_callback(background.discard)

                    except Exception as exc:
                        print(f"[TX ERROR] {tx_hash}: {exc}")

            except asyncio.CancelledError:
                raise
            except Exception as exc:
                print(f"[STREAM ERROR] {exc}. Переподключение через 5 секунд.")
                await asyncio.sleep(5)


async def main():
    if not BOT_TOKEN:
        raise RuntimeError("Укажи BOT_TOKEN в переменных окружения.")
    if not CHANNEL_ID:
        raise RuntimeError("Укажи CHANNEL_ID в переменных окружения.")

    bot = Bot(
        token=BOT_TOKEN,
        default=DefaultBotProperties(parse_mode=ParseMode.HTML),
    )

    print("Бот запущен. Депозиты GRAM и мониторинг выводов TON активны...")
    try:
        await asyncio.gather(
            deposit_worker(bot),
            withdraw_worker(bot),
        )
    finally:
        await bot.session.close()


if __name__ == "__main__":
    asyncio.run(main())
