# PR dashboard

A local page that lists your Jira tasks with open pull requests and shows what each one still needs:
review comments, approvals, CI, merge conflicts, the manual tester report and the smoke/automation run.
GitHub and Jira are read live while the page is open; nothing leaves your machine except those reads.

## Requirements

- macOS (the Jira token is read from the Keychain)
- Python 3 (tested with 3.14), no packages to install
- The `gh` CLI, signed in with `gh auth login`

## Setup

1. Create a read-only Jira API token: https://id.atlassian.com/manage-profile/security/api-tokens >
   **Create API token with scopes** > app **Jira** > scope `read:jira-work`.
2. Copy the token, then save it from the clipboard in your login Keychain under the name `pr-dashboard-jira`,
   with your Jira e-mail as the account. Do not let `-w` prompt for it: the prompt cuts input at 128 characters,
   the token is longer, and Jira then answers 401. The second command empties the clipboard:

   ```bash
   security add-generic-password -s pr-dashboard-jira -a you@example.com -w "$(pbpaste)" && pbcopy < /dev/null
   ```

3. Create `settings.sh` next to `start.sh` (it stays out of git):

   ```sh
   export JIRA_SITE=yourcompany.atlassian.net
   export AUTOMATION_REPOS=repo-one,repo-two
   export JIRA_BOTS="Automation for Jira,Your Bot"
   ```

   - `JIRA_SITE`: your Jira site; the page reads its cloud id from it at start.
   - `AUTOMATION_REPOS`: repositories whose pull requests must run smoke and automation (`qa/smoke` and
     `Automation Result`) although their base branch does not require them. Where the branch protection requires
     either check, the page finds it itself. Any other repository shows **Gerekmiyor** until a result arrives.
   - `JIRA_BOTS`: Jira accounts whose comments never count as a comment waiting for you.

4. Start it and open http://127.0.0.1:8790:

   ```bash
   ./start.sh
   ```

   If macOS asks whether `security` may read the item, choose **Allow**, not Always Allow.
   The terminal line shows `Jira: canlı` and the Jira name it found for you.

## Notes

- Your name is taken from your newest assigned Jira issue. If it is wrong, start with `JIRA_NAME="Name Surname" ./start.sh`.
- Another port: `PORT=8800 ./start.sh`.
- Tests: `python3 -m unittest test_server`.
