# Getting 4K from Netflix

A plain-English guide. No coding needed. Follow it top to bottom.

**Status:** the 4K *manifest* is available, which means Netflix offers the 2160p stream when the request is made correctly. The *licence* step has not yet returned keys for a 2160p track on this setup. So treat this page as the correct configuration, not a guarantee — see [Where this stands](#where-this-stands) at the end.

If you only want a normal download, you can skip this page. Netflix works with the default setup: the account-credentials path already downloads 1080p.

This page is only needed for 4K.

## The short version

Netflix gives you a high-quality stream only when you ask for it the way a supported TV app asks for it.
Molt now does that for you, but you have to give it the right key file first.

In order, you need:

1. A **PlayReady** key file (`.prd`), not a Widevine one (`.wvd`).
2. That file pointed at in your Unshackle settings.
3. Netflix cookies in your Unshackle cookies folder.
4. Patience: Netflix allows only a few 4K requests per two hours.

## Why this matters

There are two kinds of DRM key file, and two ways Molt can sign in to Netflix.

| Key file | What you get |
| --- | --- |
| `.wvd` (Widevine) | 1080p through the account-credentials path. 540p if you sign in with browser cookies. |
| `.prd` (PlayReady) | The full ladder, up to 2160p, if your account allows it. |

A `.wvd` file is not broken. If you use account credentials (your email and password), Molt already downloads **1080p** today, and this page is not needed.

The 540p limit only affects the **browser-cookie** sign-in. Netflix refuses to hand the higher streams to that kind of client unless the request carries a PlayReady challenge.

**Both kinds still work.** If you only have a `.wvd` file, keep using it: credentials-based downloads are 1080p. Switching to `.prd` is what unlocks 4K.

## Step 1: Get a PlayReady key file

You need a `.prd` file that represents a device Netflix trusts for high quality.
A TV-class device at security level 3000 is what gives you 2160p.

Put the file in the folder named under `directories:` → `prds` in your settings file.
If you have not changed it, that is the `PRDs` folder inside Unshackle's own data directory.

To find it, look at your settings file and read the path:

```bash
grep -A10 "^directories:" ~/.config/unshackle/unshackle.yaml
```

Then list what is already there. The names usually show the security level:

```bash
ls "<the prds path from above>"
```

Look for `sl3000` in the name for 4K. A file named `..._sl2000.prd` will give you 1080p instead. That is still better than 540p.

> Do not commit this file to a repository or share it. It is tied to a device.

## Step 2: Point Unshackle at it

Open your Unshackle settings file. On most systems:

```text
~/.config/unshackle/unshackle.yaml
```

Find the `cdm` section and add a `playready` line under `NF`. It should look like this:

```yaml
cdm:
  NF:
    playready: mytv
```

`mytv` is the file name from step 1 **without** the `.prd` ending.
If your file is `mytv.prd`, you write `mytv`.

Keep any existing `widevine` line if you want the fallback, but **put `playready:` first**:

```yaml
cdm:
  NF:
    playready: mytv
    widevine: some-widevine-device
```

Order matters. When both are listed, Unshackle loads the first one. If `widevine` comes first you stay on the 540p path.

Save the file.

## Step 3: Make sure your Netflix cookies are in place

Molt needs you to be logged in. It reads your browser login from a cookie file.

The file normally lives in the folder named under `directories:` → `cookies` in your settings file, and is called `NF.txt`:

```bash
grep -A10 "^directories:" ~/.config/unshackle/unshackle.yaml
ls "<the cookies path from above>/NF.txt"
```

It must contain two entries:

- `NetflixId`
- `SecureNetflixId`

You can check without opening the values:

```bash
grep -c -E "NetflixId|SecureNetflixId" "<the cookies path from above>/NF.txt"
```

A `2` (or more) means they are present. A `0` means they are missing and you need to export fresh cookies from a logged-in browser.

## Step 4: Run the download

This is the same command you always use. The 4K path is chosen automatically once the PlayReady key is configured.

```bash
unshackle dl NF <title-id>
```

You can also pass a Netflix URL.

### Asking for 4K explicitly

By default Molt picks the best track it is offered. To be certain you get the top one, ask for it:

```bash
unshackle dl -q 2160 NF <title-id>
```

### Checking before you download

To see what is available without downloading anything, list the tracks:

```bash
unshackle dl --list NF <title-id>
```

Look at the `Video` line in the output. You want to see something like:

```text
[H.265, SDR] | en | 3840x2160 @ 15000 kb/s | hevc-main10-L51-dash-cenc-prk-do
```

If it says `540p` or `1920x1080` instead, read the next section.

## If you still do not get 4K

Work down this list. Stop at the first one that fixes it.

**1. Your key file is not being used.**
Run with `--list` and look at the top of the output. Molt prints which key it loaded:

```text
Loaded PlayReady CDM: <name> (L3000)
```

If it says `Widevine` instead, step 2 did not take effect. Check the spelling of the name in your settings file.

**2. You are rate-limited.**
This is the most common cause. Netflix allows only a small number of high-quality requests per account in a window. The reference client uses **ten requests per two hours** for 4K.

Symptoms: it worked earlier today, and now the same title only offers 540p.

What to do: stop making requests and wait about two hours. Then try once, not repeatedly.
Repeated retries make the wait longer, not shorter.

**3. The title itself is not 4K.**
Older shows and some catalogue titles are HD or SD only. Try a recent Netflix original to test.

**4. Your account tier does not include 4K.**
Netflix sells a plan with 4K and one without. If your plan tops out at 1080p, no key file will change that.

**5. Your `.prd` file is from a lower-security device.**
An `sl2000` file is expected to cap at 1080p. You need an `sl3000` file for 2160p.

> Causes 1 and 2 are confirmed. Causes 3, 4 and 5 are reasoned from how Netflix behaves, not proven by a test on this setup. Treat them as things to rule out, not as a diagnosis.

## What "4K" actually means here

You are downloading the same file Netflix would send to a 4K TV: HEVC video at up to 2160p.

If you ask for a range or codec that the title does not offer, Molt skips the title and says why. Add `--best-available` (also called `--warn-only`) if you would rather it take the closest match instead of skipping.

## A word on being a good citizen

Two things worth knowing:

- **Do not hammer it.** Ten 4K requests per two hours is the recommended ceiling. Going far past it can get your account limited, and in bad cases your connection blocked. Use `--list` while experimenting: it reads the catalogue without asking for a licence.
- **Never commit your key files or cookies.** They are yours alone. Keep them out of git, and keep the files readable only by you.

## Quick reference

| I want to... | Do this |
| --- | --- |
| Check what quality I can get | `unshackle dl --list NF <id>` |
| Download the best available | `unshackle dl NF <id>` |
| Force 4K | `unshackle dl -q 2160 NF <id>` |
| Know which key was loaded | Look for `Loaded ... CDM` in the output |
| Fix a sudden drop to 540p | Wait about two hours, then try once |

## Where this stands

What is proven:

- With a PlayReady key, Netflix offers the 2160p stream in the manifest. Without one, it offers at most 540p.
- Account credentials with a Widevine key already download 1080p. That is unaffected.

What is not proven:

- That a 2160p track can be **decrypted** on this setup. Every licence attempt so far was refused, and every refusal happened while the account was rate-limited, so the two cannot be told apart yet.
- That an `sl2000` key is limited to 1080p. That is expected, not tested.

If you set this up and still get 1080p or 540p, that is the known open issue rather than something you did wrong. Report it with the `Loaded ... CDM` line and the `Video` line from `--list`.
