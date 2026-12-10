#!/usr/bin/env python3
"""
Atyro-style Discord PRoot VPS bot
Requires: Python 3.11.4+, Linux x86_64 host, discord.py 2.x
IMPORTANT:
- PRoot is not a security boundary or a real virtual machine.
- RAM/CPU values below are allocation policy only unless host cgroups are configured.
- Disk values are checked as requested allocations, not hard filesystem quotas.
- Do not expose this bot to untrusted users on a production host without proper isolation.
"""

import asyncio
import copy
import json
import os
import platform
import posixpath
import re
import shutil
import subprocess
import sys
import tarfile
import time
import urllib.request
from pathlib import Path

import discord
from discord import app_commands
from discord.ext import commands

try:
    import config
except ImportError as exc:
    raise SystemExit("Missing config.py. Create it using the provided template.") from exc


VERSION = "2.1.0"
HOME = Path(__file__).resolve().parent
BIN_DIR = HOME / "bin"
VPS_DIR = HOME / "vps"
DOWNLOAD_DIR = HOME / "downloads"
CONFIG_FILE = HOME / "vps-data.json"
PROOT = BIN_DIR / "proot"
ARCH = platform.machine().lower()
PROOT_URL = "https://proot.gitlab.io/proot/bin/proot"

OS_LIST = {
    "ubuntu-24.04": {
        "name": "Ubuntu 24.04 LTS",
        "url": "https://cloud-images.ubuntu.com/releases/server/server/24.04/release/ubuntu-24.04-server-cloudimg-amd64-root.tar.xz",
        "compression": "xz",
    },
    "ubuntu-22.04": {
        "name": "Ubuntu 22.04 LTS",
        "url": "https://cloud-images.ubuntu.com/releases/releases/22.04/release/ubuntu-22.04-server-cloudimg-amd64-root.tar.xz",
        "compression": "xz",
    },
    "debian-12": {
        "name": "Debian 12 Bookworm",
        "url": "https://github.com/debuerreotype/docker-debian-artifacts/raw/dist-amd64/bookworm/rootfs.tar.xz",
        "compression": "xz",
    },
    "debian-13": {
        "name": "Debian 13 Trixie",
        "url": "https://github.com/debuerreotype/docker-debian-artifacts/raw/dist-amd64/trixie/rootfs.tar.xz",
        "compression": "xz",
    },
    "alpine": {
        "name": "Alpine Linux",
        "url": "https://dl-cdn.alpinelinux.org/alpine/latest-stable/releases/x86_64/alpine-minirootfs-latest-x86_64.tar.gz",
        "compression": "gz",
    },
}

DEFAULT_RESOLV = "nameserver 1.1.1.1\nnameserver 8.8.8.8\nnameserver 8.8.4.4\n"
DEPLOY_LOCK = asyncio.Lock()
TERMINAL_PROCESSES = {}  # vps_id -> asyncio.subprocess.Process
TERMINAL_URLS = {}       # vps_id -> sshx URL
TERMINAL_READERS = {}    # vps_id -> reader task
VPS_STATES = {}          # vps_id -> "running" | "stopped" | "installing"

ANSI_RE = re.compile(r"\x1b\[[0-9;]*[A-Za-z]")
SSHX_URL_RE = re.compile(r"https://sshx\.io/s/[A-Za-z0-9]+(?:#[A-Za-z0-9_\-]+)?")
VALID_ID_RE = re.compile(r"^[0-9]{1,6}$")


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------
def initialize():
    for directory in (BIN_DIR, VPS_DIR, DOWNLOAD_DIR):
        directory.mkdir(parents=True, exist_ok=True)
    if not CONFIG_FILE.exists():
        save_data({"version": VERSION, "instances": {}})
    if not PROOT.exists():
        try:
            install_proot()
        except Exception as exc:
            print(f"Warning: could not install PRoot at startup: {exc}")


def load_data():
    try:
        data = json.loads(CONFIG_FILE.read_text(encoding="utf-8"))
        if not isinstance(data, dict) or not isinstance(data.get("instances"), dict):
            raise ValueError("Invalid VPS data file")
        return data
    except (OSError, json.JSONDecodeError, ValueError):
        return {"version": VERSION, "instances": {}}


def save_data(data):
    data["version"] = VERSION
    temp = CONFIG_FILE.with_suffix(".tmp")
    temp.write_text(json.dumps(data, indent=2), encoding="utf-8")
    temp.replace(CONFIG_FILE)


def get_user_vps(user_id):
    instances = load_data()["instances"]
    for vps_id, info in instances.items():
        if str(info.get("owner_id")) == str(user_id):
            return vps_id, info
    return None, None


def get_vps(vps_id):
    instances = load_data()["instances"]
    return instances.get(str(vps_id))


def is_admin(user_id) -> bool:
    return str(user_id) in {str(x) for x in getattr(config, "ADMIN_IDS", [])}


def can_manage(user, vps_info) -> bool:
    """Admins can manage any VPS; users can only manage their own."""
    if is_admin(user.id):
        return True
    return vps_info and str(vps_info.get("owner_id")) == str(user.id)


def next_vps_id():
    used = []
    for item in VPS_DIR.iterdir():
        if item.is_dir() and item.name.isdigit():
            used.append(int(item.name))
    return str(max(used, default=0) + 1)


def clean_sshx_url(text: str) -> str | None:
    """Strip ANSI escapes and find a valid sshx.io session URL."""
    stripped = ANSI_RE.sub("", text)
    match = SSHX_URL_RE.search(stripped)
    return match.group(0) if match else None


def get_fixed_resources():
    """Return the one resource allocation configured for every VPS."""
    resources = getattr(config, "VPS_RESOURCES", None)
    if not isinstance(resources, dict):
        raise RuntimeError("VPS_RESOURCES is missing in config.py")
    result = {
        "ram_gb": int(resources["ram_gb"]),
        "cpu": int(resources["cpu"]),
        "disk_gb": int(resources["disk_gb"]),
    }
    if min(result.values()) <= 0:
        raise ValueError("RAM, CPU and Disk values must be positive.")
    return result


def download_file(url, destination):
    destination = Path(destination)
    temporary = destination.with_name(destination.name + ".part")
    request = urllib.request.Request(
        url, headers={"User-Agent": "Discord-PRoot-VPS-Bot/2.1"}
    )
    try:
        with urllib.request.urlopen(request, timeout=90) as response:
            with temporary.open("wb") as output:
                shutil.copyfileobj(response, output, length=1024 * 1024)
        if not temporary.exists() or temporary.stat().st_size == 0:
            raise RuntimeError("Downloaded root filesystem is empty.")
        temporary.replace(destination)
    finally:
        temporary.unlink(missing_ok=True)


def install_proot():
    if ARCH not in ("x86_64", "amd64"):
        raise RuntimeError(f"Unsupported host architecture: {ARCH}")
    if PROOT.exists():
        try:
            PROOT.chmod(0o755)
            result = subprocess.run(
                [str(PROOT), "--version"],
                capture_output=True, text=True, timeout=15,
                env={**os.environ, "PROOT_NO_SECCOMP": "1"},
            )
            if result.returncode == 0:
                return
        except (OSError, subprocess.SubprocessError):
            pass
        PROOT.unlink(missing_ok=True)

    download_file(PROOT_URL, PROOT)
    PROOT.chmod(0o755)
    result = subprocess.run(
        [str(PROOT), "--version"],
        capture_output=True, text=True, timeout=15,
        env={**os.environ, "PROOT_NO_SECCOMP": "1"},
    )
    if result.returncode != 0:
        PROOT.unlink(missing_ok=True)
        raise RuntimeError("Downloaded PRoot binary failed verification.")


def safe_extract_rootfs(archive, destination, compression):
    if not hasattr(tarfile, "data_filter"):
        raise RuntimeError("Python 3.11.4+ is required for safe tar extraction.")
    mode = "r:xz" if compression == "xz" else "r:gz"
    destination = Path(destination).resolve()

    def safe_filter(member, extraction_path):
        name = member.name
        if name.startswith("/"):
            raise tarfile.FilterError(f"Unsafe absolute archive path: {name}")
        normalized = posixpath.normpath(name)
        if normalized == ".." or normalized.startswith("../"):
            raise tarfile.FilterError(f"Path traversal in archive: {name}")
        if member.isdev() or member.isfifo():
            return None
        member = copy.copy(member)
        if member.issym() and member.linkname.startswith("/"):
            target = member.linkname.lstrip("/")
            parent = posixpath.dirname(member.name) or "."
            member.linkname = posixpath.relpath(target, parent)
        if member.islnk() and member.linkname.startswith("/"):
            member.linkname = member.linkname.lstrip("/")
        return tarfile.data_filter(member, str(destination))

    with tarfile.open(archive, mode) as tar:
        tar.extractall(path=destination, filter=safe_filter)


def write_resolv(rootfs):
    resolv = Path(rootfs) / "etc" / "resolv.conf"
    resolv.parent.mkdir(parents=True, exist_ok=True)
    if resolv.is_symlink():
        resolv.unlink()
    elif resolv.exists():
        resolv.chmod(0o644)
    resolv.write_text(DEFAULT_RESOLV, encoding="utf-8")


def create_vps_sync(vps_id, owner_id, os_key, resources):
    os_info = OS_LIST[os_key]
    destination = VPS_DIR / vps_id
    archive = DOWNLOAD_DIR / f"{vps_id}.rootfs.tar"

    if destination.exists():
        raise RuntimeError("VPS directory already exists.")

    try:
        download_file(os_info["url"], archive)
        destination.mkdir(parents=True, exist_ok=False)
        safe_extract_rootfs(archive, destination, os_info["compression"])

        for directory in ("root", "tmp", "dev", "proc", "sys", "run", "etc"):
            (destination / directory).mkdir(parents=True, exist_ok=True)
        (destination / "tmp").chmod(0o1777)
        write_resolv(destination)

        metadata = {
            "id": vps_id,
            "owner_id": str(owner_id),
            "os": os_info["name"],
            "os_key": os_key,
            "resources": resources,
            "created": time.strftime("%Y-%m-%d %H:%M:%S"),
            "state": "installed",
        }
        (destination / ".vps-info.json").write_text(
            json.dumps(metadata, indent=2), encoding="utf-8"
        )
        data = load_data()
        data["instances"][vps_id] = metadata
        save_data(data)
        return metadata
    except Exception:
        shutil.rmtree(destination, ignore_errors=True)
        raise
    finally:
        archive.unlink(missing_ok=True)


def rootfs_shell(vps_id):
    rootfs = VPS_DIR / vps_id
    if not rootfs.is_dir():
        raise RuntimeError("VPS files are missing.")
    shell = "/bin/bash" if (rootfs / "bin/bash").exists() else "/bin/sh"
    if not (rootfs / shell.lstrip("/")).exists():
        raise RuntimeError("No supported shell exists in this VPS.")
    return rootfs, shell


def proot_base_args(vps_id):
    rootfs, shell = rootfs_shell(vps_id)
    write_resolv(rootfs)
    args = [
        str(PROOT), "-0", "-r", str(rootfs),
        "-b", "/dev", "-b", "/proc", "-b", "/sys",
        "-b", "/etc/resolv.conf:/etc/resolv.conf",
        "-w", "/root",
    ]
    return args, shell


# ---------------------------------------------------------------------------
# Terminal lifecycle
# ---------------------------------------------------------------------------
async def stop_terminal(vps_id):
    process = TERMINAL_PROCESSES.pop(vps_id, None)
    TERMINAL_URLS.pop(vps_id, None)
    reader = TERMINAL_READERS.pop(vps_id, None)
    if process and process.returncode is None:
        process.terminate()
        try:
            await asyncio.wait_for(process.wait(), timeout=5)
        except asyncio.TimeoutError:
            process.kill()
            await process.wait()
    if reader and not reader.done():
        reader.cancel()
    VPS_STATES[vps_id] = "stopped"


async def terminal_reader(vps_id, process):
    try:
        while True:
            line = await process.stdout.readline()
            if not line:
                break
            text = line.decode("utf-8", errors="replace")
            url = clean_sshx_url(text)
            if url:
                TERMINAL_URLS[vps_id] = url
    except asyncio.CancelledError:
        pass


async def start_terminal(vps_id):
    existing = TERMINAL_PROCESSES.get(vps_id)
    if existing and existing.returncode is None and TERMINAL_URLS.get(vps_id):
        VPS_STATES[vps_id] = "running"
        return TERMINAL_URLS[vps_id]

    await stop_terminal(vps_id)
    args, shell = proot_base_args(vps_id)
    command = "curl -sSf https://sshx.io/get | sh -s run"
    env = os.environ.copy()
    env.update({
        "HOME": "/root", "USER": "root", "LOGNAME": "root",
        "SHELL": shell, "TERM": "xterm-256color", "PROOT_NO_SECCOMP": "1",
    })
    process = await asyncio.create_subprocess_exec(
        *args, shell, "-lc", command,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.STDOUT,
        env=env,
    )
    TERMINAL_PROCESSES[vps_id] = process
    reader = asyncio.create_task(terminal_reader(vps_id, process))
    TERMINAL_READERS[vps_id] = reader
    VPS_STATES[vps_id] = "installing"

    for _ in range(180):
        await asyncio.sleep(0.5)
        url = TERMINAL_URLS.get(vps_id)
        if url:
            VPS_STATES[vps_id] = "running"
            return url
        if process.returncode is not None:
            break

    await stop_terminal(vps_id)
    raise RuntimeError(
        "SSHX did not return a session URL. Check that curl is installed in the guest "
        "and that the VPS has outbound internet access."
    )


# ---------------------------------------------------------------------------
# Embeds
# ---------------------------------------------------------------------------
def embed(title, description, color=discord.Color.orange()):
    return discord.Embed(title=title, description=description, color=color)


def vps_overview(vps_id, info, state):
    resources = info.get("resources", {})
    url = TERMINAL_URLS.get(vps_id)
    return (
        f"**VPS ID:** `{vps_id}`\n"
        f"**OS:** {info.get('os', 'Unknown')}\n"
        f"**Created:** {info.get('created', 'Unknown')}\n"
        f"**RAM allocation:** {resources.get('ram_gb', '?')} GB\n"
        f"**CPU allocation:** {resources.get('cpu', '?')} cores\n"
        f"**Disk allocation:** {resources.get('disk_gb', '?')} GB\n"
        f"**State:** {state}\n"
        f"**Terminal:** {'Running' if url else 'Stopped'}"
    )


# ---------------------------------------------------------------------------
# Bot setup
# ---------------------------------------------------------------------------
intents = discord.Intents.default()
bot = commands.Bot(command_prefix="!", intents=intents)


@bot.event
async def on_ready():
    try:
        synced = await bot.tree.sync()
        print(f"Logged in as {bot.user} | Synced {len(synced)} slash commands")
    except Exception as exc:
        print(f"Slash command sync failed: {exc}")


# ---------------------------------------------------------------------------
# /deploy
# ---------------------------------------------------------------------------
@bot.tree.command(name="deploy", description="Deploy your personal Linux VPS")
@app_commands.describe(operating_system="Choose the Linux distribution")
@app_commands.choices(operating_system=[
    app_commands.Choice(name="Ubuntu 24.04 LTS", value="ubuntu-24.04"),
    app_commands.Choice(name="Ubuntu 22.04 LTS", value="ubuntu-22.04"),
    app_commands.Choice(name="Debian 12", value="debian-12"),
    app_commands.Choice(name="Debian 13", value="debian-13"),
    app_commands.Choice(name="Alpine Linux", value="alpine"),
])
async def deploy(
    interaction: discord.Interaction,
    operating_system: app_commands.Choice[str],
):
    await interaction.response.defer(ephemeral=True, thinking=True)

    if not getattr(config, "BOT_TOKEN", ""):
        await interaction.followup.send("BOT_TOKEN is missing in config.py.", ephemeral=True)
        return

    try:
        allocation = get_fixed_resources()
    except Exception as exc:
        await interaction.followup.send(f"Invalid resource profile: {exc}", ephemeral=True)
        return

    async with DEPLOY_LOCK:
        old_id, _ = get_user_vps(interaction.user.id)
        if old_id:
            await interaction.followup.send(
                f"You already have VPS **#{old_id}**. Only one VPS per Discord account is allowed.",
                ephemeral=True,
            )
            return

        vps_id = next_vps_id()
        status = embed(
            "VPS Deployment Started",
            f"**VPS ID:** `{vps_id}`\n"
            f"**OS:** {OS_LIST[operating_system.value]['name']}\n"
            f"**RAM:** {allocation['ram_gb']} GB  •  **CPU:** {allocation['cpu']} cores  •  "
            f"**Disk allocation:** {allocation['disk_gb']} GB\n\n"
            "Downloading and extracting the Linux filesystem. This may take a few minutes.",
        )
        await interaction.followup.send(embed=status, ephemeral=True)

        try:
            await asyncio.to_thread(
                create_vps_sync, vps_id, interaction.user.id,
                operating_system.value, allocation
            )
            await asyncio.to_thread(install_proot)
            terminal_url = await start_terminal(vps_id)
            done = embed(
                "VPS Deployed Successfully",
                f"**VPS ID:** `{vps_id}`\n"
                f"**OS:** {OS_LIST[operating_system.value]['name']}\n"
                f"**RAM allocation:** {allocation['ram_gb']} GB\n"
                f"**CPU allocation:** {allocation['cpu']} cores\n"
                f"**Disk allocation:** {allocation['disk_gb']} GB\n\n"
                f"**SSHX Terminal:** {terminal_url}\n\n"
                "Keep this URL private. Anyone who has it may be able to access this terminal.",
                discord.Color.green(),
            )
            await interaction.followup.send(embed=done, ephemeral=True)
        except Exception as exc:
            data = load_data()
            data["instances"].pop(vps_id, None)
            save_data(data)
            shutil.rmtree(VPS_DIR / vps_id, ignore_errors=True)
            await interaction.followup.send(
                embed=embed("Deployment Failed", f"`{type(exc).__name__}: {exc}`", discord.Color.red()),
                ephemeral=True,
            )


# ---------------------------------------------------------------------------
# /vps
# ---------------------------------------------------------------------------
@bot.tree.command(name="vps", description="View your VPS information")
async def vps_info(interaction: discord.Interaction):
    vps_id, info = get_user_vps(interaction.user.id)
    if not info:
        await interaction.response.send_message("You do not have a VPS. Use `/deploy`.", ephemeral=True)
        return
    state = VPS_STATES.get(vps_id, "stopped")
    await interaction.response.send_message(
        embed=embed("Your VPS", vps_overview(vps_id, info, state)), ephemeral=True
    )


# ---------------------------------------------------------------------------
# /terminal
# ---------------------------------------------------------------------------
@bot.tree.command(name="terminal", description="Start or retrieve your VPS SSHX terminal")
async def terminal(interaction: discord.Interaction):
    vps_id, info = get_user_vps(interaction.user.id)
    if not info:
        await interaction.response.send_message("You do not have a VPS. Use `/deploy`.", ephemeral=True)
        return
    await interaction.response.defer(ephemeral=True, thinking=True)
    try:
        url = await start_terminal(vps_id)
        await interaction.followup.send(
            f"Your VPS **#{vps_id}** terminal: {url}\nKeep this private; anyone with the URL may access it.",
            ephemeral=True,
        )
    except Exception as exc:
        await interaction.followup.send(f"Could not start SSHX: `{exc}`", ephemeral=True)


# ---------------------------------------------------------------------------
# /manage - unified management menu
# ---------------------------------------------------------------------------
class VPSAction(discord.ui.Select):
    def __init__(self, vps_id: str):
        self.vps_id = vps_id
        options = [
            discord.SelectOption(label="Start / Resume", value="start", emoji="▶️",
                                 description="Start the terminal for this VPS"),
            discord.SelectOption(label="Stop", value="stop", emoji="⏹️",
                                 description="Stop the terminal process"),
            discord.SelectOption(label="Restart", value="restart", emoji="🔄",
                                 description="Stop then start the terminal"),
            discord.SelectOption(label="Refresh Terminal URL", value="url", emoji="🔗",
                                 description="Fetch the current SSHX URL"),
            discord.SelectOption(label="Show Information", value="info", emoji="ℹ️",
                                 description="Show VPS details and status"),
            discord.SelectOption(label="Reinstall OS", value="reinstall", emoji="💿",
                                 description="Wipe filesystem and reinstall"),
            discord.SelectOption(label="Delete VPS", value="delete", emoji="🗑️",
                                 description="Permanently delete this VPS"),
        ]
        super().__init__(placeholder="Choose an action for your VPS...", options=options, min_values=1, max_values=1)

    async def callback(self, interaction: discord.Interaction):
        await handle_action(interaction, self.vps_id, self.values[0])


class ManageView(discord.ui.View):
    def __init__(self, vps_id: str):
        super().__init__(timeout=180)
        self.add_item(VPSAction(vps_id))


class AdminVPSSelect(discord.ui.Select):
    def __init__(self, instances: dict):
        options = []
        for vps_id, info in sorted(instances.items(), key=lambda kv: int(kv[0]))[:25]:
            options.append(discord.SelectOption(
                label=f"VPS #{vps_id} - {info.get('os', 'Unknown')[:40]}",
                value=vps_id,
                description=f"Owner: {info.get('owner_id')} | state: {VPS_STATES.get(vps_id, 'stopped')}",
            ))
        if not options:
            options = [discord.SelectOption(label="No VPS instances", value="none")]
        super().__init__(placeholder="Select a VPS to manage...", options=options, min_values=1, max_values=1)

    async def callback(self, interaction: discord.Interaction):
        if self.values[0] == "none":
            await interaction.response.send_message("No VPS instances exist.", ephemeral=True)
            return
        await interaction.response.send_message(
            f"Managing VPS **#{self.values[0]}**", view=ManageView(self.values[0]), ephemeral=True
        )


class AdminView(discord.ui.View):
    def __init__(self, instances: dict):
        super().__init__(timeout=180)
        self.add_item(AdminVPSSelect(instances))


async def handle_action(interaction: discord.Interaction, vps_id: str, action: str):
    info = get_vps(vps_id)
    if not info:
        await interaction.response.send_message(f"VPS **#{vps_id}** no longer exists.", ephemeral=True)
        return
    if not can_manage(interaction.user, info):
        await interaction.response.send_message(
            "You are not allowed to manage this VPS. Only the owner or an admin can.", ephemeral=True
        )
        return

    await interaction.response.defer(ephemeral=True, thinking=True)

    try:
        if action == "info":
            state = VPS_STATES.get(vps_id, "stopped")
            await interaction.followup.send(embed=embed(f"VPS #{vps_id}", vps_overview(vps_id, info, state)), ephemeral=True)

        elif action == "start":
            url = await start_terminal(vps_id)
            await interaction.followup.send(
                f"VPS **#{vps_id}** started.\n**Terminal:** {url}", ephemeral=True
            )

        elif action == "stop":
            await stop_terminal(vps_id)
            await interaction.followup.send(f"VPS **#{vps_id}** stopped.", ephemeral=True)

        elif action == "restart":
            await stop_terminal(vps_id)
            url = await start_terminal(vps_id)
            await interaction.followup.send(
                f"VPS **#{vps_id}** restarted.\n**Terminal:** {url}", ephemeral=True
            )

        elif action == "url":
            url = TERMINAL_URLS.get(vps_id)
            if url:
                await interaction.followup.send(f"**Terminal:** {url}", ephemeral=True)
            else:
                await interaction.followup.send("No terminal is running. Use Start.", ephemeral=True)

        elif action == "reinstall":
            await stop_terminal(vps_id)
            os_key = info.get("os_key")
            if not os_key or os_key not in OS_LIST:
                await interaction.followup.send("Stored OS is not recognised. Cannot reinstall.", ephemeral=True)
                return
            resources = info.get("resources") or get_fixed_resources()
            vps_path = VPS_DIR / vps_id
            shutil.rmtree(vps_path, ignore_errors=True)
            data = load_data()
            data["instances"].pop(vps_id, None)
            save_data(data)
            await asyncio.to_thread(create_vps_sync, vps_id, info["owner_id"], os_key, resources)
            url = await start_terminal(vps_id)
            await interaction.followup.send(
                f"VPS **#{vps_id}** reinstalled with {OS_LIST[os_key]['name']}.\n**Terminal:** {url}",
                ephemeral=True,
            )

        elif action == "delete":
            await stop_terminal(vps_id)
            shutil.rmtree(VPS_DIR / vps_id, ignore_errors=True)
            data = load_data()
            data["instances"].pop(vps_id, None)
            save_data(data)
            await interaction.followup.send(f"VPS **#{vps_id}** deleted.", ephemeral=True)

        else:
            await interaction.followup.send("Unknown action.", ephemeral=True)

    except Exception as exc:
        await interaction.followup.send(f"Action failed: `{type(exc).__name__}: {exc}`", ephemeral=True)


@bot.tree.command(name="manage", description="Manage your VPS (start/stop/restart/reinstall/delete)")
async def manage(interaction: discord.Interaction):
    vps_id, info = get_user_vps(interaction.user.id)
    if not info:
        await interaction.response.send_message("You do not have a VPS. Use `/deploy`.", ephemeral=True)
        return
    await interaction.response.send_message(
        f"Manage VPS **#{vps_id}**", view=ManageView(vps_id), ephemeral=True
    )


# ---------------------------------------------------------------------------
# /delete (shortcut, still ownership-checked)
# ---------------------------------------------------------------------------
@bot.tree.command(name="delete", description="Permanently delete your VPS and its files")
@app_commands.describe(confirm="Type DELETE to confirm permanent deletion")
async def delete_vps(interaction: discord.Interaction, confirm: str):
    if confirm != "DELETE":
        await interaction.response.send_message("Confirmation must be exactly `DELETE`.", ephemeral=True)
        return
    vps_id, info = get_user_vps(interaction.user.id)
    if not info:
        await interaction.response.send_message("You do not have a VPS.", ephemeral=True)
        return
    await interaction.response.defer(ephemeral=True, thinking=True)
    await stop_terminal(vps_id)
    shutil.rmtree(VPS_DIR / vps_id, ignore_errors=True)
    data = load_data()
    data["instances"].pop(vps_id, None)
    save_data(data)
    await interaction.followup.send(f"VPS **#{vps_id}** and its stored files have been deleted.", ephemeral=True)


# ---------------------------------------------------------------------------
# Admin commands
# ---------------------------------------------------------------------------
@bot.tree.command(name="admin-vps-list", description="Admin: list all deployed VPS instances")
async def admin_vps_list(interaction: discord.Interaction):
    if not is_admin(interaction.user.id):
        await interaction.response.send_message("You are not authorized to use this command.", ephemeral=True)
        return
    instances = load_data()["instances"]
    if not instances:
        await interaction.response.send_message("No VPS instances found.", ephemeral=True)
        return
    lines = []
    for vps_id, info in sorted(instances.items(), key=lambda item: int(item[0])):
        state = VPS_STATES.get(vps_id, "stopped")
        lines.append(
            f"`{vps_id}` • <@{info.get('owner_id')}> • {info.get('os', 'Unknown')} • {state}"
        )
    description = "\n".join(lines)
    if len(description) > 3900:
        description = description[:3900] + "\n…"
    await interaction.response.send_message(embed=embed("All VPS Instances", description), ephemeral=True)


@bot.tree.command(name="admin-manage", description="Admin: manage any user's VPS")
async def admin_manage(interaction: discord.Interaction):
    if not is_admin(interaction.user.id):
        await interaction.response.send_message("You are not authorized to use this command.", ephemeral=True)
        return
    instances = load_data()["instances"]
    if not instances:
        await interaction.response.send_message("No VPS instances found.", ephemeral=True)
        return
    await interaction.response.send_message(
        "Select the VPS you want to manage:", view=AdminView(instances), ephemeral=True
    )


# ---------------------------------------------------------------------------
# Entry point
# ---------------------------------------------------------------------------
def main():
    if platform.system() != "Linux":
        raise SystemExit("This bot must run on a Linux host.")
    if sys.version_info < (3, 11, 4):
        raise SystemExit("Python 3.11.4 or newer is required.")
    initialize()
    token = getattr(config, "BOT_TOKEN", "")
    if not token or token == "PUT_YOUR_DISCORD_BOT_TOKEN_HERE":
        raise SystemExit("Set BOT_TOKEN in config.py.")
    bot.run(token)


if __name__ == "__main__":
    import sys
    main()