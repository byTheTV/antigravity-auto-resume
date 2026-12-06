# Antigravity Auto Resume

Resume an interrupted task in the same Google Antigravity chat after the model quota resets.

## Installation

Requires Windows, Antigravity App 2.38.0, and Python 3.11.

1. On GitHub, select **Code → Download ZIP** and extract the archive.
2. Run `enable.cmd`. When the installer finishes, close the console and restart Antigravity.
3. Keep Antigravity open to resume on schedule. After restarting Windows, open Antigravity to start the worker again.

## How it works

When a task stops because its model quota is exhausted, the script stores the chat ID and schedules a retry. If Antigravity reports a reset time, the script waits until one minute after that time. If the reset time is unavailable, the retry delays are one, two, four, and six hours, with an extra minute added to each. There are up to four automatic attempts per interrupted task.

When a retry is due, the worker checks that the chat is idle and uses Antigravity's `agentapi` to send a message asking the agent to continue. If you resume manually before the scheduled attempt, the pending retry is canceled when the model starts.

The queue persists across restarts. Retries expire 24 hours after their scheduled time. Antigravity's **AI Credit Overages** setting controls whether a request can use paid credits.

## Queue a chat that stopped before installation

Open PowerShell in the extracted folder. In the example below, replace the placeholder UUID with the conversation ID and `1h30m` with the time remaining until the quota resets.

```powershell
python .\resume.py queue '00000000-0000-0000-0000-000000000000' 1h30m
python .\resume.py status
```

To remove a specific chat from the queue, run `python .\resume.py cancel ID`.

## Disable auto-resume

Run `disable.cmd` to clear the queue and disable auto-resume for all chats, then restart Antigravity.

## Integration

The installer registers a hook and a sidecar named `auto-resume-quota` in Antigravity's global configuration. See the [hooks documentation](https://antigravity.google/docs/hooks/) and the [sidecar documentation](https://antigravity.google/docs/sidecars/).

Retry timing, cancellation, and duplicate prevention were tested with a simulated quota reset. Reading chat state was verified with Antigravity App 2.38.0. Sending a continuation to a live chat after a quota reset still needs verification.
