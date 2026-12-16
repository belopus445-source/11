# Extagram Telethon plugin

Outgoing-only Telegram client commands for a Telethon session.

## Install

```sh
python3 -m pip install -r extagram/requirements.txt
```

Keep Telegram API credentials in environment variables or a local secret
store. Do not commit the session file, API hash, or phone number.

## Wire it into a client

```python
import os
from telethon import TelegramClient
from extagram import register

client = TelegramClient(
    os.environ["EXTAGRAM_SESSION"],
    int(os.environ["EXTAGRAM_API_ID"]),
    os.environ["EXTAGRAM_API_HASH"],
)
register(client)
client.start()
client.run_until_disconnected()
```

## Commands

| command | behavior |
|---|---|
| `.id` | edits the command with the current chat and sender IDs; on a reply it also shows the replied message and sender IDs |
| `.ping` | edits the command with local handler latency |
| `.help` | lists the commands |
| `.spam <text> .<count>` | sends the text in the current chat, up to five times by default, with a 0.75 second delay |

The `.spam` limit is intentionally bounded and applies per chat. Configure the
limit and delay with `EXTAGRAM_MAX_SPAM` and `EXTAGRAM_SPAM_DELAY`; valid
ranges are 1–20 messages and 0–30 seconds. Handlers are registered as
`outgoing=True`, so incoming messages cannot trigger them.

Example:

```text
.spam hi .3
```

## Tests

```sh
python3 -m unittest extagram.test_commands
```
