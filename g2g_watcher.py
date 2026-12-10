name: G2G watcher

on:
  schedule:
    - cron: "2-57/5 * * * *"   # start a run every 5 minutes (GitHub may start it a few minutes late)
  workflow_dispatch:
    inputs:
      mode:
        description: "What to run"
        type: choice
        options: ["--test", "--dry-run", "--once"]
        default: "--test"

permissions:
  contents: write   # saves seen_offers.json back to the repo
  actions: write    # lets the keep-alive step stop GitHub from pausing the schedule

# Only one run at a time. A new run waits for the current one to finish
# (it does NOT cancel it), so checks never overlap and state never gets mixed up.
concurrency:
  group: g2g-watcher
  cancel-in-progress: false

env:
  MAX_PRICE: "35"        # your max price in USD
  RUN_SECONDS: "240"     # each run keeps checking for this long (about once a minute)

jobs:
  check:
    runs-on: ubuntu-latest
    timeout-minutes: 8
    steps:
      - uses: actions/checkout@v5

      - uses: actions/setup-python@v6
        with:
          python-version: "3.12"

      - run: pip install requests beautifulsoup4

      - name: Check G2G
        env:
          WEBHOOK_URL: ${{ secrets.WEBHOOK_URL }}
          DISCORD_USER_ID: ${{ secrets.DISCORD_USER_ID }}
          MODE: ${{ inputs.mode || '--once' }}
        run: python g2g_watcher.py "$MODE" --max "$MAX_PRICE" --for "$RUN_SECONDS"

      - name: Remember seen listings
        if: always()
        run: |
          [ -f seen_offers.json ] || exit 0
          git config user.name "github-actions[bot]"
          git config user.email "41898282+github-actions[bot]@users.noreply.github.com"
          git add seen_offers.json
          git diff --cached --quiet && exit 0
          git commit -m "Update seen listings"
          git push || { git pull --rebase && git push; }

      # GitHub pauses scheduled workflows in public repos after 60 days without activity.
      # Re-enabling the workflow every run counts as activity, so it keeps itself alive.
      - name: Keep schedule alive
        if: always()
        continue-on-error: true
        env:
          GH_TOKEN: ${{ github.token }}
          GH_REPO: ${{ github.repository }}
        run: gh workflow enable watcher.yml
