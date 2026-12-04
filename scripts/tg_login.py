#!/usr/bin/env python3
"""One-time helper: log in with your Telegram account and print a session string.

    pip install -r scripts/requirements.txt
    python scripts/tg_login.py            # QR login: scan the code with the Telegram app
    python scripts/tg_login.py --phone    # classic login with a code sent by Telegram

Asks for api_id / api_hash (from https://my.telegram.org -> API development tools).
QR login: open Telegram on your phone -> Settings -> Devices -> Link Desktop Device
and scan the code printed in the terminal. No SMS or login code involved.

The printed string goes into the TG_SESSION repository secret. Treat it like a password:
whoever has it can act as your account.
"""

import asyncio
import sys
from getpass import getpass

from telethon import TelegramClient
from telethon.errors import SessionPasswordNeededError
from telethon.sessions import StringSession

QR_TIMEOUT = 60  # seconds a single QR code is valid; a fresh one is printed after that


def print_qr(url):
    try:
        import qrcode
    except ImportError:
        print("pip install qrcode   (needed to draw the QR code)\n")
        print("Or open this URL as a QR code any other way:", url)
        return
    qr = qrcode.QRCode(border=1)
    qr.add_data(url)
    qr.print_ascii(invert=True)


async def login_qr(client):
    print("\nTelegram on your phone -> Settings -> Devices -> Link Desktop Device, then scan:\n")
    qr_login = await client.qr_login()
    while True:
        print_qr(qr_login.url)
        print(f"(waiting {QR_TIMEOUT}s, then a new code is shown)\n")
        try:
            await qr_login.wait(QR_TIMEOUT)
            return
        except asyncio.TimeoutError:
            await qr_login.recreate()
        except SessionPasswordNeededError:
            await client.sign_in(password=getpass("2FA password: "))
            return


async def login_phone(client):
    phone = input("phone (+1234567890): ").strip()
    sent = await client.send_code_request(phone)
    print(f"code sent via: {type(sent.type).__name__}")
    while True:
        code = input("code (or Enter to resend via another method): ").strip()
        if not code:
            from telethon.tl.functions.auth import ResendCodeRequest
            sent = await client(ResendCodeRequest(phone, sent.phone_code_hash))
            print(f"code resent via: {type(sent.type).__name__}")
            continue
        try:
            await client.sign_in(phone, code=code, phone_code_hash=sent.phone_code_hash)
            return
        except SessionPasswordNeededError:
            await client.sign_in(password=getpass("2FA password: "))
            return


async def main():
    api_id = int(input("api_id: ").strip())
    api_hash = getpass("api_hash (typed without echo): ").strip()
    client = TelegramClient(StringSession(), api_id, api_hash)
    await client.connect()
    try:
        if "--phone" in sys.argv:
            await login_phone(client)
        else:
            await login_qr(client)
        me = await client.get_me()
        print(f"\nLogged in as {me.first_name} (id {me.id}).")
        print("\nTG_SESSION (copy the whole line into the repository secret):\n")
        print(client.session.save())
        print()
    finally:
        await client.disconnect()


if __name__ == "__main__":
    asyncio.run(main())
