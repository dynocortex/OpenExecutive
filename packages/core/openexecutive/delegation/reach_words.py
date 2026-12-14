"""What the web app calls the dial of how far it writes as a person, for
text the server shows about it: Delegate → Act as me's "How far it goes as
you" card (packages/ui/src/components/settings/ReachCard.tsx, lib/reach.ts),
with its steps Off, When you ask and Your inbox. A refusal or a reason that
names the switch names it as the screen does; a UI parity test holds the
two in step."""
from __future__ import annotations

REACH_DIAL = "How far it goes as you"
REACH_OFF = "Off"
REACH_WHEN_ASKED = "When you ask"
REACH_INBOX = "Your inbox"

# Refusals of something that needs it to write as the person at all (the
# Act as me card says the same: ActAsMeCard.tsx).
WRITES_FIRST = f"Set {REACH_DIAL} to {REACH_WHEN_ASKED} or {REACH_INBOX} first."
# Refusals of something that needs replies to the person's inbox.
INBOX_FIRST = f"Set {REACH_DIAL} to {REACH_INBOX} first."
INBOX_TO_SEND = f"Set {REACH_DIAL} to {REACH_INBOX} to send from here, or send it from your mailbox."
# Reasons on What it may do.
INBOX_NOT_SET = f"{REACH_DIAL} isn't set to {REACH_INBOX}."
WRITES_OFF = f"{REACH_DIAL} is {REACH_OFF}"
