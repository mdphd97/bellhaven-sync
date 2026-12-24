# Running it

## Settings

They live in `.env`, which Git ignores. Only `CRM_TOKEN` is required.

| Setting | Default | What it does |
|---|---|---|
| `CRM_TOKEN` | none | Your API token. The review page never shows it |
| `SITE_URL` | the assessment site | The website and the CRM's API. Has to start with https:// |
| `DB_PATH` | `bellhaven.db` | Where the decisions are kept |
| `MAX_DROP_PERCENT` | 10 | A bigger drop in the number of communities than this looks like a broken website, so nothing is treated as gone |
| `MAX_EVIDENCE_HOURS` | 36 | Older evidence than this can't be approved until you compare again |

If Bellhaven really does sell a large part of its communities at once, raise the limit for one run:

```bash
MAX_DROP_PERCENT=40 uv run python -m bellhaven.run
```

```powershell
$env:MAX_DROP_PERCENT = "40"; uv run python -m bellhaven.run; Remove-Item Env:MAX_DROP_PERCENT
```

## When the website can't be read properly

A page that fails or has changed its layout stops the run, and the queue stays as it was. If every page works but the numbers don't add up, the run continues without treating any account as gone. The website states two totals: the directory's own, and how many communities Bellhaven says it has. Communities linked only from the home or About page make up the difference between them. The Results page says which check failed.

## Every day at 06:00

The daily run only reads. It adds proposals for a person to review and never writes to the CRM. All three schedules use the computer's own time zone and follow daylight saving time, so once a year the gap between two runs is 23 hours and once it is 25. If one run is still going when the next starts, the second one stops by itself.

| System | File | Install |
|---|---|---|
| Linux | [schedule/crontab](../schedule/crontab) | `crontab -e`, paste, and set the two paths |
| macOS | [schedule/com.bellhaven.sync.plist](../schedule/com.bellhaven.sync.plist) | Set the paths, copy to `~/Library/LaunchAgents`, then `launchctl bootstrap` as described in the file |
| Windows | [schedule/windows-task.ps1](../schedule/windows-task.ps1) | `powershell -ExecutionPolicy Bypass -File schedule\windows-task.ps1` |

Output goes to `run.log` in the project folder, and each run is also in the review page's log. Schedulers start with a very short PATH, which is why the first two name `uv` in full. Cron skips a run if the computer is off. macOS and Windows catch up when it is on again.

It isn't a GitHub Action because a fresh runner would start without the decisions and ask everything again.

## Backing up the decisions

The database holds every decision and the log, and it is the reason a rejected item isn't proposed again tomorrow. It also keeps every reading of the CRM, about 100 KB a day, because that is how the tool notices that someone moved an account. Always use the same one.

```bash
uv run python -m bellhaven.backup                        # copies to bellhaven.db-<time>
uv run python -m bellhaven.backup --restore FILE         # puts a copy back
```

Copying is safe while the page is open. Restoring needs the page closed, checks the file first and keeps the database it replaces.

The first time a newer version opens an older database it makes a copy, named `bellhaven.db-before-v2-<time>`, and then upgrades it in one step. To go back to the older version of the tool, check out the older code and rename that copy to `bellhaven.db`. The older code can't read an upgraded database.

## Where it runs

| System | Status |
|---|---|
| Linux, Python 3.14 | Tested by hand: the full suite, the review page and a clean checkout |
| Linux, Windows and macOS, Python 3.12 and 3.14 | Tested: [CI](../.github/workflows/ci.yml) runs the full suite on all of them after every push. The review page hasn't been used by hand on Windows or macOS |
| WSL 2 | Expected to work, and the fallback if native Windows gives trouble. Keep the project in the Linux file system, not under `/mnt/c` |
| Python 3.11 or older | Not supported |
| The database on a network drive or in a synced folder | Not supported, because file locks aren't reliable there |

## When something goes wrong

| What you see | What to do |
|---|---|
| `CRM_TOKEN is not set` | Copy `.env.example` to `.env` and add the token |
| `The review page is already running` | Use the one that is open. The lock goes away when that program ends, even after a crash |
| Port 8000 is in use | Another program has it. Close that one, or change `port=8000` at the end of `app.py` |
| `The evidence is too old` | Press "Compare again now", or run `bellhaven.run` |
| `The account changed since this was proposed` | Someone edited it in the CRM. Compare again, and look at the new version |
| `Tick the box to confirm this first` | The evidence is weak. Check what the item says, tick the box and write down how you know |
| An item is "Half saved" | Open it and press "Check and finish saving". It looks at the CRM before writing anything |
| `The link to … is in the CRM, but it is not what was approved` | One of the two accounts changed while the link was being saved. The message says what changed. Correct it in the CRM, then finish the item |
| `… may be the account an earlier attempt created` | A new account may have been saved before the connection dropped, and somebody has edited it since. Nothing more is created. Compare again, and the tool works from that account |
| `could be the current account too, and wasn't reviewed` | Another owner's account turned up at the same address. Compare again, then choose between them |
| `The CRM no longer has it` on an approved item | Someone undid the change. Move it back to waiting to decide again |
| `written by a newer version of this tool` | Update the code, or restore an older copy of the database |
