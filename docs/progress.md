# Progress: places, watched marks, watching again

The rules for "where was I", the same on a phone, a PC and a TV. The code is `watch_state.py` (plain functions, no
clock, database or network); the examples both people and tests read are `tests/progress-vectors.json`. Change a rule
there first. A **unit** is an episode, a chapter, or the one unit of a film. A **sitting** is one unit opened once in
one page.

## What is kept per title
- a place per unit (seconds, length), so looking into one episode costs no other its place;
- per unit when it was last marked watched and when that was last taken off; the later of the two counts;
- the unit opened or played last on any device;
- when the title began to be watched again, if it is;
- when it was taken off Continue watching;
- the server (player) picked for it. This is no progress: the newest pick wins, and it moves nothing.

## What a device sends
Events, never "the state as I know it": a copy of the state from a phone that slept for a week would undo the week.

| Event | Means | Does |
|---|---|---|
| open | a player was opened | makes this the last unit. Never touches a place: only the player knows where it is |
| play | seconds and length, as the player reports them | sets the unit's place and makes it the last unit |
| seen / unseen | ticked or unticked by hand | marks the units; a place from before the mark is gone. Never moves to them |
| hide | taken off Continue | hides the title until something happens in it again |

## Order
1. Every event says **how long ago** it happened (`age`, ms), not what time the device thinks it is. The server works
   out its own time from that, so wrong clocks do not matter and a report that waited offline takes its true place.
2. Within a sitting (`sid`) the count (`n`) decides, whatever the time of arrival. Between sittings the time does.
3. The newest event wins per unit. An older one changes nothing, except that a finish always counts as watched
   (unless the mark was taken off later).
4. So an event may arrive late, twice or out of order. A device may send again until it gets an answer.

## Watched
- 90% played, or the player's "ended" within the last 3 minutes. "Ended" anywhere else is an advert or a broken stream.
- A finished unit has no place: it starts at 0. So does a place in the first 30 seconds.

## Watching again
- A watched unit played past 2 minutes, in a sitting begun after it was marked, starts a **round**. Everything stays
  watched; within the round a unit counts as done once it is finished after the round began.
- Playing something not watched before ends the round. A shorter look at a watched unit changes nothing.

## What is up next
1. The last unit, unless it is done (within the round, if there is one).
2. In a round: the next unit after it that is not done in the round.
3. Else the first available unit after the furthest watched one. (Gaps before it were skipped on purpose.)

## In the browser
`outbox` in `web/index.html` keeps every report in localStorage until the server has answered for it. It sends again
after 5 seconds, then more slowly up to once a minute, when the connection returns, when the page is shown, and at the
next visit. Only the newest report of a sitting is kept, plus its finish. When the page closes, what is left also goes
out as a beacon. The page empties the outbox before it asks for Continue watching, a title or a place.
If that fails, a place still waiting here is used only when it is newer than what the server has of that unit. Guests
and the unsigned "this PC" page keep nothing.

A player that resumes may first report from the start, or ignore the start time. Its reports count once playback is
within a minute of the place, was moved by hand (a jump of over 30 seconds), or has gone on for 2 minutes.

## The server of a title
Picking a server in the player keeps it for that title, on every device. Other titles open on the usual one: this
device's own ("Use ... for other titles"), else the first that answers. A kept server gives way to the usual one while
the server check (every 3 hours) calls it down, but only if the check found it well when it was picked (some players
answer the viewer but not the check) and finds another one well. It stays kept, and is used again once it answers. A page that
hosts a watch party stays on the server it plays, also after a reload, whatever the check or another device says. Guests keep their picks
in their own browser. A player that loads but shows an error cannot be noticed: pick another one.

## Not guaranteed
- When a round of watching again began, and so what is up next within it, can depend on which report arrived first
  (two devices at once, or a report that was late). Marks, places and the last unit do not.
- Players that report no position leave only "opened": Continue offers that episode from the start.

## Storage and the way back
The document is in the table `watch`. The table `progress` of the version before December 2026 gets its old fields in
the same transaction, so that version can be deployed again at any time and carries on from the current state (minus
places of units other than the last). Both rows carry the same `updated_at`; when they differ, the old version wrote
last, and its changes are taken in on the next read. Nothing has to be run for either direction. When going back is no
longer wanted, stop writing `progress`, then drop it.
