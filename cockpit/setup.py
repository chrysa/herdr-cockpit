#!/usr/bin/env python3
"""Install the cockpit setup. Idempotent: a second run changes nothing.

Steps, each skipped when already in place:
1. render templates into the state dir;
2. link ~/.config/herdr/config.toml to the rendered config (backing up what
   was there);
3. point every Claude account's status line at the rendered script;
4. install the systemd user units and helper scripts;
5. enable the cockpit plugins, reload herdr.

`--dry-run` prints the plan without touching anything. Without it, setup
refuses to apply from a checkout with uncommitted changes (a committed local
state applies; a checkout that differs from origin/main gets a note).
"""
import glob
import json
import os
import shutil
import subprocess
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import plugins  # noqa: E402
import render  # noqa: E402

ROOT = os.path.dirname(os.path.abspath(__file__))
HOME = os.path.expanduser("~")
CONFIG = "config.toml"
DOT_CONFIG = ".config"
CODEX_TODO_MARK = "<!-- chrysa.cockpit: agent-panel to-do -->"
CODEX_TODO = f"""{CODEX_TODO_MARK}
## User to-do list

Whenever the user's required next steps change, end your message with the complete
current list, one `ACTION: <step>` per line. Keep unfinished items, omit completed
items, and write `ACTION: none` when the list is empty. Only include things the user
needs to do, not your own work.
"""
UNITS = ("herdr-config-reload.path", "herdr-config-reload.service",
         "herdr-logrotate.service", "herdr-logrotate.timer")
ENABLE = ("herdr-config-reload.path", "herdr-logrotate.timer")


def herdr_path(home):
    """The herdr binary on PATH, else its installer's default (~/.local/bin/herdr)."""
    return shutil.which("herdr") or os.path.join(home, ".local", "bin", "herdr")


class Paths:
    def __init__(self, home=HOME):
        self.home = home
        self.state = os.path.join(home, ".local", "state", "chrysa.cockpit")
        self.rendered = os.path.join(self.state, "rendered")
        self.bin = os.path.join(self.state, "bin")
        self.herdr_config = os.path.join(home, DOT_CONFIG, "herdr", CONFIG)
        self.units = os.path.join(home, DOT_CONFIG, "systemd", "user")
        self.backups = os.path.join(self.state, "backups", time.strftime("%Y%m%d-%H%M%S"))

    def claude_dirs(self):
        """Claude config dirs: ~/.claude and every ~/.claude-<account> (symlinks counted once)."""
        dirs = [os.path.join(self.home, ".claude"), *glob.glob(os.path.join(self.home, ".claude-*"))]
        return sorted({os.path.realpath(d) for d in dirs if os.path.isfile(os.path.join(d, "settings.json"))})


class Setup:
    def __init__(self, paths, dry_run=False, run=subprocess.run):
        self.p = paths
        self.dry_run = dry_run
        self.run = run
        self.changes = []

    def change(self, what):
        self.changes.append(what)
        return not self.dry_run

    def backup(self, path):
        if os.path.lexists(path):
            os.makedirs(self.p.backups, exist_ok=True)
            target = os.path.join(self.p.backups, path.lstrip("/").replace("/", "__"))
            if os.path.islink(path):
                with open(target + ".link", "w") as fh:
                    fh.write(os.readlink(path))
            else:
                shutil.copy2(path, target)

    def write(self, path, content, mode=0o644):
        try:
            with open(path) as fh:
                if fh.read() == content:
                    return
        except OSError:
            pass
        if self.change(f"write {path}"):
            os.makedirs(os.path.dirname(path), exist_ok=True)
            self.backup(path)
            tmp = path + ".tmp"
            with open(tmp, "w") as fh:
                fh.write(content)
            os.chmod(tmp, mode)
            os.replace(tmp, path)

    def link(self, path, target):
        if os.path.islink(path) and os.readlink(path) == target:
            return
        if self.change(f"link {path} -> {target}"):
            self.backup(path)
            os.makedirs(os.path.dirname(path), exist_ok=True)
            if os.path.lexists(path):
                os.remove(path)
            os.symlink(target, path)

    def palette(self):
        palette = render.load_palette()
        palette["paths"] = {"config": os.path.join(self.p.rendered, CONFIG), "bin": self.p.bin,
                            "herdr": herdr_path(self.p.home)}
        return palette

    def render_templates(self, palette):
        for name in render.templates():
            mode = 0o755 if name.endswith(".sh") else 0o644
            self.write(os.path.join(self.p.rendered, name), render.render_file(name, palette), mode)
        for name in sorted(os.listdir(os.path.join(ROOT, "bin"))):
            with open(os.path.join(ROOT, "bin", name)) as fh:
                self.write(os.path.join(self.p.bin, name), fh.read(), 0o755)

    def install_config(self):
        self.link(self.p.herdr_config, os.path.join(self.p.rendered, CONFIG))
        # herdr.auto-title reads its own file, outside herdr's config dir.
        self.link(os.path.join(self.p.home, DOT_CONFIG, "herdr-auto-title", "config.env"),
                  os.path.join(self.p.rendered, "auto-title.env"))

    def update_settings(self, d, what, edit):
        """Apply edit(settings) to an account's settings.json when it changes something."""
        path = os.path.join(d, "settings.json")
        with open(path) as fh:
            settings = json.load(fh)
        before = json.dumps(settings, sort_keys=True)
        edit(settings)
        if json.dumps(settings, sort_keys=True) == before or not self.change(f"{what} {os.path.basename(d)}"):
            return
        self.backup(path)
        tmp = path + ".tmp"
        with open(tmp, "w") as fh:
            json.dump(settings, fh, indent=2)
            fh.write("\n")
        os.replace(tmp, path)

    def install_statusline(self):
        script = os.path.join(self.p.rendered, "statusline.sh")

        def edit(settings):
            line = settings.get("statusLine") or {}
            if line.get("command") != script:
                settings["statusLine"] = {"type": "command", "command": script,
                                          "padding": line.get("padding", 0),
                                          "refreshInterval": line.get("refreshInterval", 10)}

        for d in self.p.claude_dirs():
            self.update_settings(d, f"statusLine -> {script}", edit)

    def install_panel_header(self):
        """agent-panel (chrysa fork) shows agent-info's header (account, model, folder, git,
        services) and, in its Apps tab, every service of the project."""
        agent_info = os.path.join(os.path.dirname(ROOT), "agent-info")
        config = os.path.join(self.p.home, DOT_CONFIG, "herdr", "plugins", "config", "agent-panel")
        self.write(os.path.join(config, "header-command"), os.path.join(agent_info, "header.py") + "\n")
        self.write(os.path.join(config, "services-command"), os.path.join(agent_info, "panel_services.py") + "\n")
        # Nerd Font pictograms in the panel and its header (the cockpit is Linux only, with a Nerd Font).
        self.write(os.path.join(config, "icons"), "nerd\n")

    def install_codex_todo(self):
        """Codex has no SessionStart hook: agent-panel's To do tab needs its rule in AGENTS.md."""
        codex = os.path.join(self.p.home, ".codex")
        if not os.path.isdir(codex):
            return
        path = os.path.join(codex, "AGENTS.md")
        try:
            with open(path) as fh:
                current = fh.read()
        except OSError:
            current = ""
        if CODEX_TODO_MARK in current:
            return
        self.write(path, current + ("\n" if current and not current.endswith("\n") else "") + CODEX_TODO)

    def install_agent_panel_hooks(self):
        """agent-panel's To do tab and subagent progress bars need two Claude Code hooks."""
        hook = os.path.join(self.p.bin, "agent-panel-hook")

        def edit(settings):
            hooks = settings.setdefault("hooks", {})
            for event, name in (("SessionStart", "session-start"), ("SubagentStart", "subagent-start")):
                command = f"{hook} {name}"
                groups = hooks.setdefault(event, [])
                if not any(h.get("command") == command for g in groups for h in g.get("hooks", [])):
                    groups.append({"hooks": [{"type": "command", "command": command, "timeout": 5}]})

        for d in self.p.claude_dirs():
            self.update_settings(d, "agent-panel hooks", edit)

    def install_units(self, palette):
        before = len(self.changes)
        for name in UNITS:
            with open(os.path.join(ROOT, "units", name)) as fh:
                self.write(os.path.join(self.p.units, name), render.render(fh.read(), palette))
        if len(self.changes) > before and not self.dry_run:
            self.run(["systemctl", "--user", "daemon-reload"], check=False)
        for unit in ENABLE:
            active = self.run(["systemctl", "--user", "is-active", unit],
                              capture_output=True, text=True, check=False).stdout.strip() == "active"
            if not active and self.change(f"enable {unit}"):
                self.run(["systemctl", "--user", "enable", "--now", unit], check=False)

    def install_claude_integration(self):
        """herdr's native Claude Code integration (session id, state) in every account.

        Without it herdr cannot tell which session a pane runs, so the account and
        model tokens stay empty for that account's agents.
        """
        for d in self.p.claude_dirs():
            env = {**os.environ, "CLAUDE_CONFIG_DIR": d}
            out = self.run(["herdr", "integration", "status"], capture_output=True, text=True,
                           check=False, env=env).stdout or ""
            line = next((l for l in out.splitlines() if l.startswith("claude:")), "")
            if "current" not in line and self.change(f"herdr integration install claude ({os.path.basename(d)})"):
                self.run(["herdr", "integration", "install", "claude"], check=False, env=env,
                         capture_output=True)

    def install_opencode_theme(self):
        """Link the rendered theme into opencode and select it in tui.json(c)."""
        config_dir = os.path.join(self.p.home, DOT_CONFIG, "opencode")
        if not os.path.isdir(config_dir):
            return
        self.link(os.path.join(config_dir, "themes", "chrysa-cockpit.json"),
                  os.path.join(self.p.rendered, "opencode-theme.json"))
        for name in ("tui.json", "tui.jsonc"):
            path = os.path.join(config_dir, name)
            if not os.path.exists(path):
                continue
            try:
                with open(path) as fh:
                    tui = json.load(fh)
            except ValueError:
                return  # comments or trailing commas: leave the user's file alone
            if tui.get("theme") != "chrysa-cockpit" and self.change(f"opencode theme in {path}"):
                self.backup(path)
                tui["theme"] = "chrysa-cockpit"
                with open(path, "w") as fh:
                    json.dump(tui, fh, indent=2)
                    fh.write("\n")
            return

    def enable_plugins(self):
        """Reconcile installed plugins with plugins.toml (install, enable, disable; never uninstall)."""
        actions, _ = plugins.diff(plugins.load_manifest(), plugins.installed(self.run))
        for action in actions:
            if self.change("herdr " + " ".join(action)):
                self.run(["herdr", *action], check=False)

    def apply(self):
        palette = self.palette()
        self.render_templates(palette)
        self.install_config()
        self.install_statusline()
        self.install_agent_panel_hooks()
        self.install_panel_header()
        self.install_codex_todo()
        self.install_units(palette)
        self.install_opencode_theme()
        self.install_claude_integration()
        self.enable_plugins()
        if self.changes and not self.dry_run:
            self.run(["herdr", "server", "reload-config"], check=False, capture_output=True)
        return self.changes


def source_drift(root=os.path.dirname(ROOT), run=subprocess.run):
    """Why this checkout should not be applied, or None (`synapse sync` guard).

    Applying uncommitted or unpushed templates would install a setup nobody
    else can reproduce, and the next clean setup would silently undo it.
    """
    def git(*args):
        return run(["git", "--no-optional-locks", "-C", root, *args], capture_output=True, text=True)
    if git("rev-parse", "--is-inside-work-tree").returncode != 0:
        return None  # installed from a release archive: nothing to compare
    if git("status", "--porcelain").stdout.strip():
        return "uncommitted changes in the cockpit checkout"
    return None


def source_note(root=os.path.dirname(ROOT), run=subprocess.run):
    """A committed checkout that differs from origin/main: applied anyway, noted."""
    def git(*args):
        return run(["git", "-C", root, *args], capture_output=True, text=True)
    head = git("rev-parse", "HEAD").stdout.strip()
    upstream = git("rev-parse", "origin/main").stdout.strip()
    if upstream and head != upstream:
        return "checkout differs from origin/main (not pushed yet)"
    return None


def main():
    dry_run = "--dry-run" in sys.argv
    plan = Setup(Paths(), dry_run=True).apply()
    if dry_run or not plan:
        for change in plan:
            print("would " + change)
        if not plan:
            print("nothing to do: cockpit already in place")
        return
    import status  # local: status imports setup lazily too
    herdr_state, herdr_detail = status.check_herdr_version()
    if herdr_state != "ok":
        print(f"refusing to apply: {herdr_detail}. The config uses keys this server does not know.")
        sys.exit(1)
    drift = source_drift()
    if drift:
        print(f"refusing to apply: {drift}. Commit or stash first.")
        for change in plan:
            print("would " + change)
        sys.exit(1)
    note = source_note()
    if note:
        print(f"note: {note}; applying.")
    for change in Setup(Paths(), dry_run=False).apply():
        print(change)


if __name__ == "__main__":
    main()
