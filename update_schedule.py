import os
import base64
import json
import time
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

import gspread
from gspread.exceptions import APIError
from oauth2client.service_account import ServiceAccountCredentials
import requests

# ============================================================
# CONFIG
# ============================================================
CREDENTIALS_FILE = 'credentials.json'

FIXTURES_SHEET_ID = '1j6ZN3N8aXnB9vKFdWeXhY-fyo8aH1JlmhWZWHwzgu-E'
FRIENDLY_TAB = 'Friendly Fixtures'
LEAGUECUP_TAB = 'League & Cup Fixtures'
FX_DATE = 0; FX_TIME = 1; FX_HOME = 2; FX_AWAY = 3; FX_STATUS = 7

OUR_TEAMS = ('11A', '11B', '11C')
PRAGUE_TZ = ZoneInfo('Europe/Prague')

# GitHub repo + workflow file to update
GITHUB_REPO = 'expediansunited-coder/galaksia-lineup'          # e.g. 'expediansunited-coder/galaksia-lineup'
WORKFLOW_PATH = '.github/workflows/main.yml'
GITHUB_TOKEN = os.environ.get('WORKFLOW_PAT', '')

# The script the workflow runs (keep identical to your current main.yml)
RUN_SCRIPT = 'lineup.py'

# ============================================================
# HELPERS
# ============================================================
def get_client():
    scope = ['https://spreadsheets.google.com/feeds',
             'https://www.googleapis.com/auth/drive']
    creds = ServiceAccountCredentials.from_json_keyfile_name(CREDENTIALS_FILE, scope)
    return gspread.authorize(creds)

def parse_date(value):
    s = (value or '').strip()
    if not s:
        return None
    s = s.split(' ')[0]
    for fmt in ('%m/%d/%Y', '%m/%d/%y', '%Y-%m-%d'):
        try:
            return datetime.strptime(s, fmt).date()
        except ValueError:
            continue
    return None

def retry_gspread(fn, *args, **kwargs):
    for attempt in range(5):
        try:
            return fn(*args, **kwargs)
        except APIError as e:
            if '503' not in str(e) or attempt == 4:
                raise
            time.sleep(2 ** attempt)

def parse_time(value):
    s = (value or '').strip()
    if not s:
        return None

    s = s.replace('.', ':')

    for fmt in ('%H:%M', '%H:%M:%S', '%I:%M %p'):
        try:
            return datetime.strptime(s, fmt).time()
        except ValueError:
            continue

    return None


def match_run_crons_next_7_days(client):
    """Return exact UTC cron lines for matches in the anchored Tuesday-Monday range.

    For each match:
    - start 2 hours before kick-off
    - run 6 times
    - every 30 minutes
    """

    today = datetime.now(PRAGUE_TZ).date()

    # Anchor to the most recent Monday.
    # If today is Monday, anchor is today.
    # If GitHub delays the Monday run into Tuesday, anchor is still the previous Monday.
    anchor_monday = today - timedelta(days=today.weekday())

    start = anchor_monday + timedelta(days=1)   # Tuesday after anchor Monday
    end = anchor_monday + timedelta(days=7)     # next Monday inclusive

    cron_entries = {}

    ss = retry_gspread(client.open_by_key, FIXTURES_SHEET_ID)

    for tab in (FRIENDLY_TAB, LEAGUECUP_TAB):
        try:
            ws = retry_gspread(ss.worksheet, tab)
        except Exception:
            continue

        for row in retry_gspread(ws.get_all_values)[1:]:
            if len(row) <= max(FX_DATE, FX_TIME, FX_HOME, FX_AWAY, FX_STATUS):
                continue

            if (row[FX_STATUS] or '').strip() != 'Completed':
                continue

            d = parse_date(row[FX_DATE])
            if not d or d < start or d > end:
                continue

            home = (row[FX_HOME] or '').strip().upper()
            away = (row[FX_AWAY] or '').strip().upper()

            if home not in OUR_TEAMS and away not in OUR_TEAMS:
                continue

            kickoff_time = parse_time(row[FX_TIME])
            if not kickoff_time:
                continue

            kickoff_local = datetime(
                d.year,
                d.month,
                d.day,
                kickoff_time.hour,
                kickoff_time.minute,
                tzinfo=PRAGUE_TZ
            )

            # 6 runs: KO-2h, KO-1h30, KO-1h, KO-30m, KO, KO+30m
            for offset_minutes in (-120, -90, -60, -30, 0, 30):
                run_local = kickoff_local + timedelta(minutes=offset_minutes)
                run_utc = run_local.astimezone(ZoneInfo('UTC'))

                cron = "%d %d %d %d *" % (
                    run_utc.minute,
                    run_utc.hour,
                    run_utc.day,
                    run_utc.month
                )

                cron_entries[run_utc] = cron

    return [cron_entries[dt] for dt in sorted(cron_entries)]

def build_crons(crons):
    if not crons:
        # No matches -> a schedule that never fires (Feb 30 doesn't exist)
        return ["0 0 30 2 *"]

    return crons

def build_workflow_yaml(crons):
    schedule_lines = ''.join("    - cron: '%s'\n" % cron for cron in crons)

    return (
        "name: Lineup Poster\n"
        "\n"
        "on:\n"
        "  schedule:\n"
        "%s"
        "  workflow_dispatch:\n"
        "\n"
        "permissions:\n"
        "  contents: write\n"
        "\n"
        "jobs:\n"
        "  run:\n"
        "    runs-on: ubuntu-latest\n"
        "    steps:\n"
        "      - name: Checkout repository\n"
        "        uses: actions/checkout@v4\n"
        "        with:\n"
        "          fetch-depth: 0\n"
        "\n"
        "      - name: Set up Python\n"
        "        uses: actions/setup-python@v5\n"
        "        with:\n"
        "          python-version: '3.11'\n"
        "\n"
        "      - name: Install dependencies\n"
        "        run: pip install -r requirements.txt\n"
        "\n"
        "      - name: Write secret files\n"
        "        run: |\n"
        "          echo '${{ secrets.CREDENTIALS_JSON }}' > credentials.json\n"
        "          echo '${{ secrets.META_CONFIG_JSON }}' > meta_config.json\n"
        "\n"
        "      - name: Generate images\n"
        "        run: python \"%s\" --generate-only\n"
        "\n"
        "      - name: Commit generated images\n"
        "        run: |\n"
        "          git config user.name \"github-actions\"\n"
        "          git config user.email \"actions@github.com\"\n"
        "          git add output/*.png 2>/dev/null || echo \"no images to add\"\n"
        "          git commit -m \"Add generated line-up images\" || echo \"nothing to commit\"\n"
        "          git fetch origin main\n"
        "          git rebase origin/main\n"
        "          git push origin HEAD:main\n"
        "\n"
        "      - name: Post to Meta\n"
        "        run: python \"%s\" --post-only\n"
        "\n"
        "      - name: Remove generated images\n"
        "        run: |\n"
        "          git rm -f output/*.png 2>/dev/null || echo \"nothing to remove\"\n"
        "          git commit -m \"Clean up line-up images\" || echo \"nothing to commit\"\n"
        "          git fetch origin main\n"
        "          git rebase origin/main\n"
        "          git push origin HEAD:main\n"
        % (schedule_lines, RUN_SCRIPT, RUN_SCRIPT)
    )

def github_get_file_sha(repo, path, token):
    r = requests.get(
        'https://api.github.com/repos/%s/contents/%s' % (repo, path),
        headers={'Authorization': 'token %s' % token,
                 'Accept': 'application/vnd.github+json'})
    if r.status_code == 200:
        return r.json().get('sha')
    return None

def github_put_file(repo, path, token, new_content, sha, message):
    body = {
        'message': message,
        'content': base64.b64encode(new_content.encode('utf-8')).decode('utf-8'),
    }
    if sha:
        body['sha'] = sha
    r = requests.put(
        'https://api.github.com/repos/%s/contents/%s' % (repo, path),
        headers={'Authorization': 'token %s' % token,
                 'Accept': 'application/vnd.github+json'},
        data=json.dumps(body))
    r.raise_for_status()
    return r.json()

# ============================================================
# MAIN
# ============================================================
def main():
    if not GITHUB_TOKEN:
        print('FATAL: WORKFLOW_PAT env var not set.')
        return

    client = get_client()
    raw_crons = match_run_crons_next_7_days(client)
    crons = build_crons(raw_crons)
    
    print('New crons:')
    for cron in crons:
        print(' -', cron)
    
    new_yaml = build_workflow_yaml(crons)
    sha = github_get_file_sha(GITHUB_REPO, WORKFLOW_PATH, GITHUB_TOKEN)
    github_put_file(GITHUB_REPO, WORKFLOW_PATH, GITHUB_TOKEN, new_yaml, sha,
                    'Weekly schedule update')
    print('main.yml updated.')


if __name__ == '__main__':
    main()
