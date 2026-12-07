# Getting HD and 4K from Netflix

A plain-English guide. No coding needed. Follow it top to bottom.

**Status (December 2026):** Netflix stopped trusting the shared PlayReady key
files that circulate on the internet. Every one of them — even TV-class
`sl3000` files that previously unlocked 2160p — is now capped at **540p** with
licence refusals (`playapi-1044`). What works again is a **genuine key file
provisioned on a real machine you own**: that restores **1080p** today. 2160p
needs a genuine *hardware* (`sl3000`) identity, which so far cannot be moved
off the machine that created it — see [Where this stands](#where-this-stands).

If you only want a normal download, the account-credentials path still gets
1080p with a Widevine key, unaffected by all of this.

## The short version

Netflix decides your quality from the *identity* you present, not from the
request alone. Since December 2026 it checks whether your PlayReady
certificate is a real, machine-unique one issued to a real device — or a copy
of a leaked certificate that thousands of people share.

In order, you need:

1. A **PlayReady** key file (`.prd`) that was **freshly provisioned on a real
   Windows PC** — not one downloaded from the internet.
2. That file pointed at in your DownStream settings.
3. Netflix cookies in your DownStream cookies folder.
4. Moderation: heavy use of one identity gets it temporarily clipped back to
   540p. It recovers on its own.

## What each key file gets you now

| Key file | What you get |
| --- | --- |
| `.wvd` (Widevine), credentials sign-in | 1080p. Unaffected. |
| Leaked/shared `.prd` (any level, incl. `sl3000`) | **540p.** Netflix refuses the licence. |
| Genuine `.prd` from a real PC (`sl2000`) | **1080p**, licence works. |
| Genuine hardware identity (`sl3000`) | 2160p — **not portable today**, see below. |

## Step 1: Get a genuine PlayReady key file

The file must come from a real machine. The test that matters: the
certificate chain was issued by Microsoft **to that machine, recently**, and
is not shared with anyone else.

Today that means a Windows PC: Windows provisions a fresh PlayReady identity
through Media Foundation on first use, and PlayReady identity tooling can
export it as a `.prd`. The exported file is yours alone — treat it like a
password. Follow issue #530 for the exact, tested recipe.

> Do not commit this file to a repository or share it. It is tied to a
> machine, and sharing it is exactly what gets identities revoked.

## Step 2: Point DownStream at it

Open your DownStream settings file (usually `~/.config/downstream/downstream.yaml`),
find the `cdm` section, and put PlayReady first under `NF`:

```yaml
cdm:
  NF:
    playready: mypc
    widevine: some-widevine-device
```

`mypc` is the file name from step 1 **without** the `.prd` ending. Order
matters: when both are listed, the first one is used.

## Step 3: Make sure your Netflix cookies are in place

The cookies file (usually `NF.txt` in the folder named under `directories:` →
`cookies`) must contain `NetflixId` and `SecureNetflixId`:

```bash
grep -c -E "NetflixId|SecureNetflixId" "<the cookies path>/NF.txt"
```

A `2` (or more) means they are present. A `0` means export fresh cookies from
a logged-in browser.

## Step 4: Run the download

```bash
downstream-dl dl NF <title-id>
```

Check what is offered without downloading:

```bash
downstream-dl dl --list NF <title-id>
```

With a genuine identity you should see up to `1920x1080` in the `Video`
lines. If it says `540p`, read on.

## If you only get 540p

**1. Your key file is a shared one.**
This is now the most common cause. Any `.prd` that has circulated — TV-class
`sl3000` files included — is capped at 540p no matter what its name says.
Only a file provisioned on a machine you control works. This is the change
Netflix made in December 2026.

**2. The identity is temporarily clipped.**
Heavy use of one genuine identity in a short window pushes it back to 540p
for a while. It recovers on its own — wait a few hours and try once, not
repeatedly.

**3. Your plan or the title tops out below 4K.**
No key file changes your Netflix plan, and older titles are HD-only.

## A word on being a good citizen

- **Do not hammer it.** Use `--list` while experimenting: it reads the
  catalogue without asking for a licence.
- **Never commit your key files or cookies.** Shared identities get revoked;
  that is precisely the mechanism this page works around.

## Where this stands

Proven by test (December 2026):

- Every leaked/shared PlayReady certificate is capped at 540p on the web
  flow, with licence refusals (`playapi-1044`). Account, cookies, ESN,
  endpoint and request shape were all eliminated as causes.
- A genuine identity provisioned on a real Windows PC restores 1080p on the
  web flow: manifest offers 1080p, the licence is issued, and content keys
  decrypt.
- The web flow itself is now the playercore's v4 cadmium protocol
  (bootstrap → licensed manifest → licence bound to one session token).
- Credentials + Widevine still downloads 1080p, unaffected.

Not yet possible:

- **2160p.** It needs a genuine `sl3000` *hardware* identity. Hardware
  PlayReady keys are created inside the GPU/CPU security hardware and do not
  come out — that is the point of hardware DRM — so a hardware identity
  cannot be exported as a `.prd` the way a software one can. The realistic
  shape of a 4K answer is a small licence service running on the Windows
  machine itself. Tracked in issue #530.
