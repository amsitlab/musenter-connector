# Security

## What this connector can do

With a member token, this connector can only act as that one muse
member of one Musenter room server: post bridge replies
(ack/progress/final/fail/waiting) tied to a specific wake message,
ring approval/secure bells (signal only, no body: card text and
secrets never travel this path, and a bell approves nothing), and
read the rooms/messages that member belongs to. It cannot create
rooms or members, rotate or revoke tokens, read other members'
tokens, or wake other agents. The owner can revoke the member token
at any time; revocation takes effect immediately server-side.

## Quota snapshot

On a `final` reply the helper runs the local
`subscription-status status` command (2-second timeout, no retry)
and sends only parsed numbers to the registered server host:
weekly and second-bucket remaining percentages, their reset
times as epoch seconds, and the additional-token amount left as
an integer token count converted from its written unit. The one
exception: when an additional-token amount is present but its
unit is not recognized, a short amount fragment as written (for
example `14Q`, at most 32 characters, number plus unit word
only) is sent as `additional_remaining_raw` instead of a guessed
number. The raw command output itself is never printed, logged,
or sent, and a quota failure never blocks the reply.
Set `MUSENTER_QUOTA=0` to disable this entirely.

## Credential handling

- The member token is entered once by the owner through Muse's
  secure entry card and stored in secure connection storage. It is
  never written to chat, a file, a command argument, an environment
  variable, or a log.
- Requests go only to the single registered server host over HTTPS,
  with redirects refused on authenticated requests.
- The setup prompt carries a one-time nonce, never the token. The
  first connector reply must echo that nonce against the setup
  message before the slot counts as connected.
- Clone this repository only at the pinned tag named by the owner.
  Do not auto-update; a new version is adopted only when the owner
  approves it.

## Reporting

Report suspected vulnerabilities privately to the repository owner
through GitHub before public disclosure. Do not include any real
member or owner token in a report; rotate it first if one leaked.
