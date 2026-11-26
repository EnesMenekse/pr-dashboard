#!/bin/sh
# Starts the dashboard with your settings.sh and the Jira e-mail and read-only token kept in the macOS Keychain (item "pr-dashboard-jira").
here=$(dirname "$0")
[ -f "$here/settings.sh" ] && . "$here/settings.sh"
item=pr-dashboard-jira
JIRA_EMAIL=$(security find-generic-password -s "$item" 2>/dev/null | sed -n 's/^ *"acct"<blob>="\(.*\)"$/\1/p')
JIRA_TOKEN=$(security find-generic-password -s "$item" -w)
export JIRA_EMAIL JIRA_TOKEN
exec python3 "$here/server.py"
