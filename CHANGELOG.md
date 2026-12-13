# Changelog

Lain AI uses [semantic versioning](https://semver.org): `MAJOR.MINOR.PATCH`.
The version lives in the `VERSION` file. When `VERSION` on the `main` branch is newer than a drive's copy,
Lain offers the update at start-up (and in menu `u`), showing the short summary at the top of that
version's section below.

## 2.1.1 (2026-12-13)

Lain keeps track of which folder and which task she's working on.

- **Missing folders are reported as missing.** `list_dir` and `search_files` on a path that doesn't exist now
  say so (with the nearest existing folder and similar names) instead of returning an empty listing, so a
  missing folder is no longer mistaken for an empty one. Empty folders are labelled as empty.
- **The task's folder is pinned.** Paths named in a request are repeated in every phase, and a path that looks
  like a misspelling of them (or a similarly named sibling folder) gets a warning; a change there is held
  back once so the spelling can be checked.
- **Pasted material stays with its task.** Long pasted text is still kept word for word through context
  summaries, but only for the task it belongs to. Material from an earlier task goes to the notes, so an old
  project's request is never restated as the current one. Summaries now say plainly when the user moved on.
- **Memory stays on topic.** Notes about a project folder only reach the prompt when the request names that
  project; notes about past projects are marked as background.
- **MTP drafting is now opt-in** (empty file `data/mtp`) while it's being benchmarked.

## 2.1.0 (2026-12-13)

Lain reads things bigger than her memory, searches code by shape, finds what she learned by meaning, and
answers faster on models that can draft ahead.

- **deep_read: inputs bigger than the context.** Ask about a huge log, a whole project folder, a long document
  or a long command output: the app cuts it into parts, Lain reads each part in a fresh context and keeps only
  what bears on the question (with file:line labels and exact quotes), then the notes are combined into one
  answer. Nothing is skipped, and the conversation only gets the result.
- **code_search: find code by its shape** (ast-grep). Every call or definition of a form, whatever the line
  breaks or names, without false hits in comments or strings.
- **Bug checks after edits.** Besides the syntax check, Python edits are checked for undefined names and
  similar real bugs (ruff), and shell scripts with ShellCheck. The findings go to Lain as advice; they never
  block an edit.
- **Code tools in menu u.** ast-grep, ruff and ShellCheck are pinned, checksum-verified official releases for
  Linux and Windows, installed on the drive (about 60 MB). Without them everything works as before.
- **Search by meaning.** With the optional search helpers (menu u, about 1 GB, they run on the CPU so the
  graphics card stays with the chat model), playbooks, topic knowledge and lessons are found by what they mean,
  and every candidate is checked by a reranker, so a past problem described in other words is still found and
  unrelated notes stay out.
- **Faster replies with MTP.** When a model carries its own multi-token prediction heads (Qwen3.8-27B does),
  the engine drafts several tokens at once. Lain checks the model file and switches it on by itself; if the
  engine can't load with it, she starts again without it. An empty file `data/no-mtp` switches it off.

## 2.0.7 (2026-12-11)

Lain breaks out of her own loops, notices when a fix didn't take, and knows when there's a screen to check.

- **Loops are broken by the app, not by you.** When Lain asks for a look-up the app already refused to re-run, the
  app now stops and makes her step back without tools: what do the results say, which assumption could be wrong,
  what different step tests it. Before, she could ask for the same `find` eight times in a row until you stepped in.
- **No more rewording the same web search.** A search that's mostly the same words as an earlier one in the request
  is refused, with a nudge to test directly instead. After six searches without a change, she steps back.
- **"It's still broken" means re-check the causes.** During execute/verify, a message like "still fullscreen" tells
  Lain to re-check every cause she found earlier and prove the code she changed actually runs (an edit in a branch
  that never runs changes nothing) before editing again. She's also told not to change values you specified (a
  window size, a name, a path) to work around a problem.
- **Tool calls written as text.** When the model types a tool call into its reply instead of making it, the app
  turns it into a real call, or (in replies without tools) removes it and notes that it did NOT run. Before, it
  stayed in the history looking done, and Lain built on an edit that never happened.
- **Knows about the screen.** The environment now says whether there's a graphical desktop (and on Wayland, that
  SDL/pygame windows open under XWayland) and how to check a window's size and fullscreen state. Coding mode checks
  GUI programs it starts instead of calling the machine headless.
- **/undo covers `sed -i 's|a|b|' file`.** Commands were split at `|` and `;` even inside quotes, so a sed using `|`
  as its delimiter lost track of the file and it wasn't backed up. Commands are now split quote-aware.
- **edit_file is easier to get right.** Trailing spaces and CRLF/LF differences no longer make an edit fail
  (indentation still has to match). When old_text isn't found, the error shows the closest lines in the file to
  copy, so she doesn't fall back to sed.
- **Context summaries don't carry stale requests.** A short request plus the app's long phase note was mistaken for
  pasted material and kept word for word in later summaries, including in an unrelated task. Only what you typed
  counts now.
- **"Pi 5" is not a pick.** After a report, a number only counts as choosing a finding when it stands alone or
  follows a picking word ("do 1 and 3", "items 2, 4", "all but 2"). "treat this as if it will run on a pi 5" used to
  tell Lain to do only finding 5 - the one she had marked skip.
- **Performance tasks start with a measurement.** When you call something slow, Lain is told to measure first (frame
  rate, time per operation, CPU) and find where the time goes. A plan without a criterion that measures the same
  number again is sent back.
- **"Same look" gets your eyes on it.** When you say it should look the same (aesthetic, animation, appearance), a
  plan needs an `ask:` check where you confirm the look.
- **No more stray test copies.** `PROGRAM &` without a time limit is refused (it kept running after the command and
  copies piled up); `timeout 10 PROGRAM & sleep 4; <check>` or a background job is the way. `pkill -f PATTERN` is
  refused because it also kills the shell running it - kill by PID or use job_stop.
- **Coding mode:** use the project's own virtualenv, never guess a setting or function name (find it), and a check only
  counts if its output could have come out differently.

## 2.0.6 (2026-12-10)

Lain can no longer shut down her own engine mid-task.

- Commands and plan steps that would stop Lain's own llama-server (`kill <its pid>`, `pkill`/`killall`/`taskkill`/
  `Stop-Process` on llama-server) are now refused outright instead of asking. Before, the user could approve it,
  and the session ended halfway through. Lain is pointed to generate_images for pictures, or gives the user the
  command to run themselves after closing Lain.

## 2.0.5 (2026-12-10)

Lain can draw pictures for a task, waits for long jobs properly, and gets out of analysis loops when you want action.

- **New tool: generate_images.** In SysAdmin and Coding modes Lain draws pictures with the image models on the
  drive and saves them where the task needs them. You approve the list first. The app pauses the chat model while
  the graphics card draws, then brings it back in the same conversation. Before, she said she couldn't make images
  and tried to install other generators.
- **Plan approval accepts what people type.** `a`, `ok`, `go for it` and similar now approve the plan. Short input
  that isn't clear asks again instead of counting as a rejection.
- **Waiting for background jobs.** `job_status` takes `wait=SECONDS` and returns as soon as the job finishes.
  Commands that only sleep are refused, and waiting no longer uses up a phase's step budget. Executing a long
  plan gets a step budget that fits the plan.
- **Hints change course.** After you type a hint at a check-in, Lain first says what it changes, then acts on it.
- **Diagnosis can't trap you.** Several hypotheses can be supported when several things contribute, what you told
  her counts as evidence, and hypotheses that can't be tested can be marked `untested`. Saying "just do it" or
  "you're going in circles" during analysis skips to the plan (you still approve it). A request that already
  includes the fix starts as a change task instead of a troubleshooting one.
- **Success checks.** `contains:` ignores spacing, case and punctuation (`nonblank` matches `non-blank`). New
  `ask:` criteria show you the output and ask you, for things only a person can judge, like how pictures look. You
  can type a note at the "didn't meet the criteria" prompt and it reaches Lain. Plans are rejected when a check
  puts `~/` inside quotes, where it isn't expanded.
- **Runaway output is stopped.** When Lain starts repeating the same lines over and over, the app stops the
  response and asks her to write it shorter, instead of letting it run on for minutes and fail.
- **Files are written with write_file.** Writing a file through a shell heredoc is refused, so every file change
  shows a diff, keeps a backup for /undo and is syntax-checked.
- **Engine key hidden.** Lain's own engine key is masked in command output (e.g. a process list).
- **New conversations.** Starting with "continue..." in a fresh conversation reminds you that /resume brings back
  the earlier one.

## 2.0.4 (2026-12-10)

Fix: saying "continue" when Lain runs over a phase's step budget no longer makes her ask again after every step.

- **Over-budget check-ins work properly.** After you choose continue (or type a hint) at the "over the step
  budget" prompt, Lain gets another full budget for that phase before asking again. Before, the prompt
  came back after every single step until the phase ended.

## 2.0.3 (2026-11-30)

Better at writing documents for people, and at keeping a document's look. Model settings now follow the makers' recommendations.

- **Model settings match the official model cards.** Research and Vision modes add Qwen's recommended
  presence penalty (1.5) against repetition loops. Vision now uses the thinking-mode settings Qwen gives for
  images (it already thinks). Qwen3.8-27B uses its own card's settings (temperature 1.0).
- **No invented qualifications.** When writing a resume, cover letter, bio or similar, Lain uses only facts
  from the person's own material. Skills or tools a job posting asks for but the person doesn't have go in a
  separate list for you to confirm, instead of into the document.
- **New tool: document_info.** Measures a PDF or DOCX (page size, page count, fonts, sizes, colours, bold,
  margins) and lists the differences against another file, so "same format as the original" is checked,
  not guessed. In Vision modes it can also show Lain the rendered pages.
- **Finishing check for documents, in every mode.** After producing a document about a person, Lain
  re-reads it against the source for unsupported claims, compares the format with the original, and checks
  the file's location and name.
- **Pasted material survives long sessions.** Long things you paste (a job posting, a document, a log) are
  kept word for word when older conversation is summarised to save space, instead of being reduced to a
  one-line mention. If they don't fit, they move to the session notes.
- **pip installs with --break-system-packages always ask first**, with a note about safer options.
- Your existing files aren't overwritten or deleted to make room for new output.

## 2.0.2 (2026-11-28)

Closes the gaps that let a "figure out why and propose a solution" request turn into unasked changes.

- **Changes always go through an approved plan.** If a request handled as a plain question tries to change
  anything (a changing command, or writing or editing a file), the app refuses and turns it into a change
  task at the PLAN phase: plan → you approve → change → verify.
- **"Propose", "suggest", "recommend", "only investigate", "don't change anything" are respected.** These
  requests run as a read-only review, and attempts to change things are refused.
- **Messages starting with a stray letter** (like a typo'd "y ...") are no longer mistaken for a short
  "yes" reply. Only genuinely short replies skip the process.
- **Undo works in every phase.** Restoring a known-good state isn't "touching", and it still asks you
  first. Requests to revert or undo are no longer turned into an investigation.
- **Commands on later lines are checked too.** A changing command after a newline (e.g. a comment line,
  then `rm`), or after `xargs`, `exec` or `time`, is now recognised as a change.
- **Comment-only commands are refused.** Commands that only contain comments or `echo` are no longer run
  as "steps".

## 2.0.1 (2026-11-28)

The offline library menu shows how big each library is and checks the space before downloading.

- Every library in menu `l` shows its current size from the Kiwix catalog (approximate when offline).
- Before downloading, Lain lists the files, the total, the free space on the drive and what's left
  afterwards. She refuses if less than 1 GB would remain, and asks you to confirm (default No).
- The developer docs size is now looked up exactly.

## 2.0.0 (2026-11-28)

Lain now runs real work as an engineering process the app controls: look first, diagnose with evidence,
check what others know, plan with a rollback, get your approval, change, verify, learn. The model does the
thinking inside each step; the app owns the process.

- **Tracks and phases.** Troubleshooting, changes and reviews (SysAdmin and Coding) run in phases:
  investigate → diagnose → research → plan → you approve → execute → verify → report. Changes skip
  diagnosis, and reviews are investigate → report. Quick questions are answered directly. A banner shows
  where she is. `/track` changes how a request is handled, and `/why` shows the phase, hypotheses,
  evidence and plan.
- **Look but don't touch, enforced.** In read-only phases, the change tools aren't offered and commands
  that would change anything are refused, including "tests" that set, load, save or restart things from
  inline code. `/allow` lifts this for the current task.
- **Evidence and hypotheses.** Every tool result gets an evidence ID (`[E7]`), and your messages during a
  task are observations (`U2`) that outrank Lain's own readings. Diagnosis needs 2–4 competing
  hypotheses, exactly one supported by a test that tells them apart, and the others refuted.
- **Fresh-context reviews at the gates.** A skeptical review of the diagnosis (does the evidence really
  support it, could a measurement be wrong, does it contradict what you saw) and a pre-mortem of the plan.
- **Research.** The `research` tool builds search queries with personal details removed (user/host
  names, home paths, IP/MAC addresses, serials, e-mail), searches the offline libraries and, when
  online, the web. It reads the best sources and returns matching known issues with fixes and sources.
- **Change plans you approve.** Each step has its action, expected effect, check and rollback, plus success
  criteria decided before anything changes. The plan is checked for completeness and shown with its
  pre-mortem for your yes/no.
- **Automatic verification and rollback.** After the change, the app runs the success criteria itself.
  If they fail, you choose: roll back (from the change journal), diagnose again, or keep and report.
- **Finish gate.** Before reporting, Lain re-reads your original request word for word.
- **Learning without retraining.** Solved problems become playbooks (symptom, cause, fix, verification,
  what misled), merged with similar ones and pruned when old. Domain facts go into topic files with sources
  (`learn`). Rules about her own mistakes are only kept if you approve them (`propose_lesson`). Matching
  playbooks, facts and lessons are offered at the start of a similar task. `/learned` lists them; all
  are stored in the vault.
- **Thinking budgets enforced by the app.** Each phase has a reasoning budget (short for routine steps,
  long for diagnosis and planning). When it runs out, she's asked to decide without further deliberation.
- **Edits that would break a file are rejected** before they're written; the file stays as it was.
  Already-broken files can still be repaired step by step.
- **Arrow keys work** in every prompt: move within the line, Home/End, word editing, and ↑/↓ history
  (kept in memory only).
- **Image Studio:** `/list` and `/delete` (last picture, numbers, ranges or all). The file manager's Trash
  can't be used for the vault (it lives in RAM, and trashing would copy pictures to the normal disk);
  Shift+Delete there also works.

## 1.4.1 (2026-11-28)

Fixes from real use of 1.4.0: the change journal no longer mistakes text for redirects, writes made from
inline code are recognised as changes, and Ctrl+C is respected.

- **Writes made from inline code count as changes.** `python3 -c`, `node -e` and heredoc scripts that call
  device or SDK setters (`set_*`, `load_profile`, `save_*`), write files, or start processes are now
  recognised as changes. They're recorded in the journal, count for the finishing check, and are blocked
  after a report until you pick.
- **No more false "changes".** A `>` or `->` inside quoted text (for example in a Python f-string) is no
  longer treated as a file redirect, so read-only commands don't appear in `/changes` or the final report.
- **Ctrl+C is final.** Stopping Lain while she's answering no longer triggers the finishing check right
  afterwards.
- Memory notes can be up to 1500 characters, and Lain is told to save one fact per note so each can be
  updated or forgotten on its own.
- SysAdmin rule: SDK/library objects are snapshots, so re-read the live state for each sample, and suspect
  the measurement when it contradicts what you can see.

## 1.4.0 (2026-11-28)

A big toolbox upgrade: every change is recorded and can be undone, edits are checked automatically, Lain
remembers how your computers are set up, reads offline documentation, and has tools for real evidence.

- **Change journal and /undo.** The app records everything Lain changes. Files are backed up before
  `write_file`/`edit_file` and before commands that write them (`sed -i`, `tee`, redirects, `cp`, `mv`, `rm`).
  For commands, the undo is worked out from the real state before they run: `systemctl`
  enable/disable/start/stop/mask, `sysctl -w` (old value), `chmod`/`chown` (old mode/owner), `mv`, `ln`,
  `mkdir`, `ufw`, `apt install/remove`, `pip install`, `crontab`. `/changes` lists them, and `/undo` (or
  `/undo all`) rolls them back after you approve. The final report is checked against this record.
  Backups live in the vault.
- **Automatic checks after every edit:** Python, JSON, TOML, XML, shell, PowerShell, JavaScript, YAML, systemd
  units, desktop entries, sudoers (`visudo -c`), sshd_config (`sshd -t`), fstab (`findmnt --verify`), nginx,
  and sysctl files (including unknown keys). A broken edit counts as a failed step.
- **Memory.** `remember` / `recall` / `forget`: lasting facts about each computer (by hostname) and about
  you, stored in the vault and shown to Lain at the start of every session. `/memory` lists them; you can
  delete or add notes.
- **Checks after reboot.** `expect_after_reboot` saves read-only checks. The next time Lain starts after a
  reboot, she offers to run them and shows pass/fail.
- **Offline docs.** The `docs` tool reads man pages (with find=WORD to get just the relevant parts),
  `--help`, `/usr/share/doc`, and PowerShell Get-Help. The new menu `l` downloads offline libraries from the
  Kiwix catalog, verified with SHA-256: Arch Wiki, 19 DevDocs references, Unix & Linux SE, Ask Ubuntu,
  Server Fault, Super User, and Wikipedia (intros or full text). They're searched through a private
  kiwix-serve on 127.0.0.1.
- **Second opinion.** When three steps in a row fail, or when Lain asks for one, the same model looks at
  the goal, the plan and the step log with a fresh context, and suggests the real cause and a different
  approach.
- **Long conversations are summarised** instead of cut: the older part is condensed into facts, decisions
  and changes, so survey results aren't lost.
- **New tools:** `find_files` (by name), `outline` (a file's structure with line numbers), `multi_edit`
  (several edits, one approval), `git` (status/diff/log/show/blame), `run_tests` (detects pytest, npm,
  cargo, go, make), `package_info` (owner, origin, dependencies, dry-run remove/install), `hardware_info`
  (board, USB link speeds with their disks, PCI drivers, SMART, sensors, GPU, kernel errors),
  `net_diag` (interfaces, VPN, DNS, router/DNS/internet tests; asks first when offline), `measure` (CPU,
  memory, GPU, a process, a folder's growth, or any command's number over time), background jobs
  (`run_command background=true`, `job_status`, `job_stop`, `/jobs`), and `notes` (a scratchpad that
  survives context trimming).
- **Vision:** `screenshot` (COSMIC, GNOME, KDE, grim, scrot, Windows) and `zoom` (crop and enlarge part of
  an image).
- **Research:** `fetch_url` reads PDFs (with pdftotext) and long pages in parts (`start`).
- The system prompt now tells Lain which tool to use for finding, knowing, proving, changing and
  remembering things.

## 1.3.0 (2026-11-28)

Security reviews that judge every finding against your actual machine, guard rails for risky "hardening"
changes, and no more invisible typing after an interrupted password prompt.

- **New security_overview tool.** Before any audit, Lain looks at what this machine actually is and what it
  exposes: desktop or server, who can log in, every service listening on the network (with the program behind
  it, including AppImages), SSH, firewall and its default policy, disk encryption, Secure Boot, updates, admin
  accounts and installed security tools. On Windows: listening ports, RDP, SMB, remote-access tools, firewall,
  antivirus, BitLocker and Secure Boot.
- **New report_findings tool.** Audit results are shown as one numbered table: for each finding, whether it
  matters on this machine, exactly what the fix changes, what the fix could break, and a do / maybe / skip
  verdict, with a recommendation line. Checklist scanners such as Lynis are written for servers; Lain now
  triages their output instead of turning it into a to-do list, and adds things scanners miss.
- **Nothing changes until you pick.** After a report, Lain can't make changes in the same request. When you
  answer with numbers ("do 2, 5" or "1-3"), Lain is told exactly which findings those numbers mean.
- **Risky changes always ask, even in auto mode, and say why:** kernel.modules_disabled and other kernel
  security settings, permanent sysctl files, restricting compilers, password expiry and account locks,
  downloading programs or piping scripts from the internet, firewall policy, stopping core services
  (network, login, SSH), bootloader, disks and partitions, package removal, and edits to sudo/PAM/SSH/login
  configuration. Reading these settings is not affected.
- **Running as root is flagged.** Started with sudo, Lain warns that every command has full control and asks
  whether to continue. She also works in your own home folder (not /root), knows who you really are, and no
  longer suggests restarting her with sudo: single commands use sudo instead.
- **Typing stays visible.** If a command is stopped while it asks for a password (sudo, ssh), the terminal
  could be left with echo off. Lain now restores the terminal after every command, before every prompt and
  on exit.
- `touch`, `truncate`, `dd`, `sysctl -w`, `ufw`, `modprobe`, `usermod`, `chage` and `passwd` count as changes
  for the finishing check.

## 1.2.1 (2026-11-28)

Safer vault saving: unplugging the drive right after closing Lain can no longer leave an empty vault.
If the vault file is damaged anyway, Lain opens the backup copy instead of refusing.

- **Saves are forced onto the drive.** The new vault is written to `vault.age.new`, checked (age header,
  sensible size), flushed to the drive with fsync, and only then swapped in. Previously it could sit in the
  computer's write cache, and pulling the drive left a 0-byte `vault.age` ("failed to read header: file is empty").
- **The backup is protected.** `vault.age` is only moved to `vault.age.bak` if it's a real sealed vault, so a
  damaged file can never replace a good backup.
- **Automatic fallback at unlock.** If your passphrase is right but `vault.age` won't open, Lain tries
  `vault.age.new` and `vault.age.bak`, tells you which copy it opened and how old it is, and keeps the backup
  until a good new vault is saved. If no copy opens, nothing is changed and the error lists what was tried.
- A vault with only a backup copy left still counts as a vault, so Lain never offers to make a new key over it.
- New vault keys are also flushed to the drive when a vault is created.
- After locking, Lain reminds you to eject the drive before unplugging it.

## 1.2.0 (2026-11-27)

New service_health tool: finds services that should be running but aren't.
A search that finds nothing no longer counts as a failed step.
Clearer feedback when a command chain stops early.

- **New tool `service_health`** (Linux + Windows, read-only): what's supposed to run but isn't.
  - Linux: failed services, services enabled for boot/login that are NOT running (and whether they started
    at all this boot), and this boot's warnings from systemd: ordering cycles, crashes, failed starts. With
    a name (e.g. `nginx`) it also shows each matching service's status, unit file ordering, recent log lines
    and every log line of this boot that mentions it.
  - Windows: automatic services that aren't running, your own scheduled tasks whose last run failed,
    errors since boot, and with a name: matching services, tasks, startup entries, processes and log events.
  - SysAdmin mode uses it first whenever something stopped working or doesn't come back after a reboot.
- **A search that finds nothing isn't a failure.** `grep`, `pgrep`, `rg` and `findstr` exiting with 1 is
  reported as "no match - that's an answer". This stops false "3 failed steps in a row" warnings.
- **`&&` chains explained.** When a command line with `&&` fails, Lain is told the commands after the failing
  one never ran: their results are missing, not empty.
- **New SysAdmin rules:** look for what's missing, not only what's running; don't chain independent checks
  with `&&`; before blaming or removing something, check whether the user set it up on purpose.

## 1.1.0 (2026-11-27)

Lain waits for your answer before acting on choices.
Multi-line pastes arrive as one message.
Repeated look-ups are caught by the loop breaker.
Updates are offered as soon as a new version is on GitHub.

- **Lain waits for your answer.** The finishing check could tell Lain to "finish the plan" right after
  she'd asked you a question, so she could act on choices you hadn't made yet. Now:
  - when her reply asks you something and she hasn't changed anything, there is no check: your
    answer comes first;
  - when she changed something *and* asks you something, she only verifies what's already done and
    repeats her question;
  - the check never pushes her to start unapproved work, and it no longer repeats every message
    about the same open plan steps (e.g. a step that's blocked waiting for admin rights).
- **Pasting works.** A multi-line paste (an error message, a screen of output) now arrives as one
  message instead of one message per line. The help text and README say so.
- **Pasted text can't answer prompts.** Keys typed or pasted earlier are thrown away before every
  "allow?", "keep going?" and "command stopped" prompt, so stray input can never approve a command.
- **Loop breaker catches repeated look-ups, not just failures.** If Lain runs the same read-only
  command or file read again and gets the same output, she's told it's nothing new. A third identical
  run isn't run at all: she gets the saved output back. After 4 such repeats Lain pauses and asks you
  whether to continue. Anything that changes the system resets this, so checking a result after a
  change still works, and so do commands that wait or watch (sleep, tail -f).
- **Clearer instructions** for every job:
  - when Lain offers choices, she stops and waits;
  - short replies like "yes on 1,3" or "keep X" get restated item by item (number + name) before she
    acts, and anything ambiguous gets a question instead of a guess;
  - reviews, audits and scans are read-only until you pick fixes, and reports use one numbered list
    so a number can only mean one thing;
  - credentials, accounts, user data and security software (antivirus, firewall, VPN) are only
    removed or disabled item by item, as you name them;
  - no re-running look-ups she already has the output of;
  - to restart her as administrator / with sudo, she tells you to start Lain again and type
    `/resume` (your conversation is already saved in the vault).
- **Updates appear as soon as they're published.** Lain used to look only at GitHub *releases* and *tags*.
  Now the start-up check and menu `u` read `VERSION` on the `main` branch first: if it's newer than the
  drive, Lain asks whether to update. Releases/tags are still used if `main` can't be read.
- **Search tips:** when a file search finds nothing, Lain is told why (the name filter matched no
  files in that folder, or the pattern is case-sensitive) so she widens the search instead of giving up.

## 1.0.0 (2026-11-26)

First versioned release.

- **New SysAdmin job** (menu `s`): Linux and Windows administration with a careful workflow.
  Lain identifies the system first, checks what already controls a device, backs up configs,
  changes one thing at a time, and verifies each change.
  Best = Qwen3.6-35B-A3B (4-bit, 64K), Mid = Qwen3.6-35B-A3B (3-bit), Laptop = Qwen3.5-9B / 4B.
  Optional **Alt** model: Gemma 4 26B-A4B as a second opinion (17 GB, download with `d`).
- **Per-job instructions** for Coding, SysAdmin, Research and Vision.
- **Loop breaker:** Lain won't rerun a command that already failed unless something changed
  in between. After 3 failures in a row she's told to step back and change approach. After 6
  failures in a row, or 25 steps on one request, she pauses and asks you whether to continue,
  stop, or take a hint.
- **Self-edit lock:** Lain can't change her own running copy on the drive unless you type
  `/selfedit`. When you talk about "the project" she works in your development copy (the git repo).
- **A subtle Lain voice:** quiet, brief, calm. It never gets in the way of exact commands or warnings.
- Coding Best/Mid now use a 64K context, so long tasks don't lose earlier output.
- **Updates from GitHub:** menu `u` also checks this repo's releases and installs a newer Lain.
  Your vault, models, quotes and splash art are kept.
- **Update check at start:** one quick request to GitHub while the hardware is scanned (silent when
  offline). If a newer Lain exists you're asked before the vault opens: update now (Lain restarts into
  it), not now, or skip this version. Create `LainAI/data/no-update-check` to switch it off.
- A few more quiet Lain touches: a short line when you disconnect, quiet greetings, lowercase asides.
- The version is shown on the splash screen, in the menu and in the installer.
- Menu shows each model's full name with its compression level (e.g. `Q4_K_XL`), its size,
  a short description and a plain "recommended" tag.
- Menu shows this machine's fast graphics memory (total + free) and slower system RAM (total + usable)
  under "What would you like to do today?", to help pick a model size.
- The online question is now "Connect to the Wired for online access? [y/n]" for every chat job
  and needs an explicit y or n.
- **Ctrl+C no longer unloads the model.** The engines run apart from the terminal's Ctrl+C, so stopping
  something never costs a multi-minute reload. They still shut down when Lain exits.
- **Check in on running commands:** a live line shows how long a command has run and how long since
  its last output. Ctrl+C stops just that command, then Enter lets Lain carry on, `b` brakes, or you
  type a hint. Commands get a 2-minute limit by default (Lain asks for longer on installs and builds).
- **SysAdmin primer rewritten as a method:** survey everything that already controls the thing
  (processes, services, autostart, scripts, logs), explain the real cause and any hard limits,
  design one owner per device using the tool's own persistent mechanisms, build small and
  **measure against the goal** (timing, CPU, log growth), make it survive reboot, clean up
  what it replaced, then report each requirement with evidence and how to undo.
- SysAdmin troubleshooting habits: check suspicions before acting on them,
  restore a known-good baseline first, read live state through the program's own API, validate the
  measurement itself, no permanent-memory writes in loops, stable IDs instead of boot-numbered paths,
  leave a sane state on stop, disable things properly and prove it, confirm dependents come back
  after a disruptive test, back up removals to one dated folder, never `pkill -f` your own command.
- **Plan tool:** for multi-step work Lain keeps a checklist (`update_plan`) that you can view any time
  with `/plan`. It's never lost to context trimming.
- **Finishing check:** in Coding and SysAdmin, when Lain has changed something, she gets one check before
  her final answer: verify each request with evidence, clean up test leftovers, make sure it survives a
  restart, finish the plan, then report changes and how to undo them.
- SysAdmin primer also: read official docs when online, keep continuous jobs to one long-running
  process (not a shell loop that launches programs), test long-running things under `timeout`,
  and propose installing missing tools instead of working around them.
- Context size falls back to the configured value when the engine log doesn't report it
  (Lain showed 32K for a 64K model).
- Menu fix: keys typed before the prompt appears are discarded, and stray arrow-key or control
  characters are removed. Input the menu doesn't understand now shows a message instead of
  quietly loading the recommended model (only Enter picks the recommended one).
