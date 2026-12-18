# LibreOffice (Word uploads): reference and bump runbook

**Reference only.** There is no CVE watch (owner, 2026-12-17): no announce-list subscription, no per-batch check, no scheduled workflow. The pinned version changes only when someone decides to bump it. Until then the sandbox is what limits a crafted file, and the kill switch turns Word uploads off without a deploy.

Plan: `docs/evidence/word-uploads/PLAN.md` (§4.1 converter, §5 sandbox, §11 rollout).

## What is in the image

- Upstream The Document Foundation (TDF) build, **LibreOffice 26.8.3.1**, x86-64 deb tarball, Writer set only. It is installed at `/opt/libreoffice26.8`, owned by root and read-only.
- **Pins** (Dockerfile `ARG`s, build stage):
  - `LO_VERSION=26.8.3.1`
  - `LO_SERIES=26.8` (the package-name and `/opt` series)
  - `LO_SHA256=e7cd3538e85818ff9dd9bb65386769fde927011242aace5a144989f4000dcabf`
  - `LO_KEY=C2839ECAD9408FBE9531C3E9F434A1EFAFEEAEA3` (TDF "LibreOffice Build Team (CODE SIGNING KEY)"). The public key is in the repo at `docker/libreoffice-build-key.asc`, so the build needs no keyserver.
- **Download:** `https://downloadarchive.documentfoundation.org/libreoffice/old/<LO_VERSION>/deb/x86_64/LibreOffice_<LO_VERSION>_Linux_x86-64_deb.tar.gz` and its `.asc`. The `old/` archive path stays put; the `stable/` path drops versions and would break rebuilds.
- **Build checks** (the image build fails on any of these):
  1. SHA-256 matches `LO_SHA256`.
  2. The key file's fingerprint is `LO_KEY`, and the `.asc` signature verifies.
  3. `ldd` finds every library for `soffice.bin` and `libmergedlo.so`.
  4. `soffice --version` prints `26.8.3`.
  5. `docker/libreoffice_smoke.py` converts a one-line `.docx` to a PDF.
- **Packages unpacked:** `libreoffice26.8`, `-ure`, `-en-us`, `-writer`, `-math`, and `libobasis26.8-core`, `-writer`, `-math`, `-graphicfilter`, `-ooofonts`, `-en-us`. Left out on purpose: `pyuno`, the Java/JavaScript/BeanShell script providers, Base/Calc/Impress, extensions and desktop integration.

## Settings (env)

| Name | Default | What it does |
|---|---|---|
| `WORD_UPLOADS_ENABLED` | `true` | **Kill switch.** `false` refuses Word files with today's `FILE_TYPE_UNSUPPORTED`, and the accepted list drops "Word (.docx)". No deploy needed. |
| `WORD_SOFFICE_PATH` | `/opt/libreoffice26.8/program/soffice` | The converter. Change it with `LO_SERIES` when the series moves on. |
| `WORD_CONVERT_TIMEOUT_SECONDS` | `60` | One conversion's limit; past it the process group is killed and the file is `FILE_UNREADABLE`. |
| `WORD_CONVERT_SLOTS_WEB` / `_WORKER` | `1` / `2` | Conversions at once per container. |
| `WORD_CONVERT_SLOT_WAIT_WEB_SECONDS` / `_WORKER_SECONDS` | `20` / `120` | How long a conversion waits for a slot. |
| `WORD_CONVERT_MAX_SLOT_WAITS` | `20` | How many times a background task is sent again (30–60 s apart) for a slot before the item fails, uncharged. |

## Start-up check (each process logs it once, at its first Word file)

```
word sandbox: abi=<N> netns=<yes|no> ready=<yes|no> dumpable=<0|1> pid1=<name>
```

- `ready` must be `yes`, or Word uploads are refused as if switched off, and the line is logged as an error ending `Word uploads refused (fail closed)`. It needs all of:
  - Landlock (`abi` 1 or more);
  - a closed network: a private one (`netns=yes`), or `abi` 4 or more (Landlock then blocks TCP);
    `netns=no` is normal where the host forbids unprivileged user namespaces (Ubuntu's AppArmor rule, e.g. GitHub's ubuntu-26.04 runners). The namespace is tried in a throwaway child first, and is never used half-made;
  - a seccomp filter that lets the converter make local (Unix) sockets only, so no TCP, UDP or DNS. It works on x86-64 and arm64.
- `probe failed (...)` means the check could not run (a busy machine). It is tried again a minute later.
- `dumpable=0` is expected (web, worker and gunicorn master).
- `pid1` should be `gunicorn` on web. If the worker shows a shell (`sh`, `bash`), change Railway's worker start command to `exec celery ...` (owner, dashboard).

## Bump runbook

1. **Pick the release.** Take the new 26.8.x (or the next series) from `https://downloadarchive.documentfoundation.org/libreoffice/old/`. Use the full 4-part version, for example `26.8.4.2`.
2. **Download and verify** in an empty scratch folder:

   ```
   V=26.8.4.2
   U="https://downloadarchive.documentfoundation.org/libreoffice/old/$V/deb/x86_64/LibreOffice_${V}_Linux_x86-64_deb.tar.gz"
   curl -fsSLO "$U"; curl -fsSLO "$U.asc"; curl -fsSLO "$U.sha256"
   sha256sum "LibreOffice_${V}_Linux_x86-64_deb.tar.gz"   # must equal the .sha256 file
   export GNUPGHOME="$(mktemp -d)"
   gpg --import /path/to/repo/docker/libreoffice-build-key.asc
   gpg --verify "LibreOffice_${V}_Linux_x86-64_deb.tar.gz.asc"   # "Good signature from LibreOffice Build Team"
   ```

   If TDF has rotated its signing key, stop: replacing `docker/libreoffice-build-key.asc` and `LO_KEY` is a decision for the owner, not part of a routine bump.
3. **Update the pins** in the Dockerfile: `LO_VERSION`, `LO_SHA256`. For a new series (for example 27.2), also update `LO_SERIES`, both `/opt/libreoffice26.8` paths in the runtime stage, the `--version` grep, and `WORD_SOFFICE_PATH`'s default in `AutoGrader/settings.py`.
4. **Test.**
   - Unpack the tarball's Writer set locally (the `dpkg-deb -x` loop from the Dockerfile) and run the Word labels against it:

     ```
     WORD_SOFFICE_PATH=<unpacked>/opt/libreoffice26.8/program/soffice \
       python manage.py test AutoGrader.tests_word_files assignments.tests_word_uploads AutoGrader.tests_reason_codes
     ```

     `RealLibreOffice` and `TheSandboxHolds` must run, not skip.
   - Build the image (it runs the build checks above): `docker build -t gap-lo-bump .`
5. **Commit and push.** One commit with the new pins, then the owner's OK to push.

## If a LibreOffice CVE needs Word off now

Set `WORD_UPLOADS_ENABLED=false` on the web and worker services and restart them. Word files are then refused with today's list, and nothing else changes. Turn it back on after the bump is live.
