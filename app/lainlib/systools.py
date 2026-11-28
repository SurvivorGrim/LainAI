"""Read-only system inspection for Lain: hardware, network, packages, measurements, screenshots.
Each returns plain text for the model. Linux first; Windows through one PowerShell call per tool."""
import glob
import json
import os
import re
import shutil
import socket
import statistics
import subprocess
import time

IS_WIN = os.name == "nt"


def _cap(argv, timeout=20):
    try:
        r = subprocess.run(argv, capture_output=True, text=True, errors="replace", timeout=timeout,
                           stdin=subprocess.DEVNULL)
        return (r.stdout + (r.stderr if not r.stdout else "")).strip()
    except (OSError, subprocess.SubprocessError):
        return ""


def _ps(script, timeout=90):
    return _cap(["powershell.exe", "-NoProfile", "-Command",
                 "[Console]::OutputEncoding=[Text.Encoding]::UTF8; $ErrorActionPreference='SilentlyContinue'; " + script],
                timeout)


def _read(p, default=""):
    try:
        with open(p, errors="replace") as f:
            return f.read().strip()
    except OSError:
        return default


def _have(x):
    return bool(shutil.which(x))


# ---------------------------------------------------------------------- hardware
_USB_SPEED = {"1.5": "USB 1 low", "12": "USB 1", "480": "USB 2 (480 Mb/s)", "5000": "USB 3 (5 Gb/s)",
              "10000": "USB 3.1/3.2 (10 Gb/s)", "20000": "USB 3.2 2x2 (20 Gb/s)", "40000": "USB4 (40 Gb/s)"}


def hardware(area="all"):
    area = (area or "all").lower()
    return _hw_win(area) if IS_WIN else _hw_linux(area)


def _hw_linux(area):
    out = []
    want = lambda a: area in ("all", a)
    if want("board"):
        d = "/sys/class/dmi/id/"
        out.append("== board ==\n%s %s, BIOS %s (%s); system: %s %s" % (
            _read(d + "board_vendor"), _read(d + "board_name"), _read(d + "bios_version"), _read(d + "bios_date"),
            _read(d + "sys_vendor"), _read(d + "product_name")))
    if want("usb"):
        rows, disks = [], {}
        for b in glob.glob("/sys/block/sd*"):
            m = re.search(r"/usb\d+/(?:[\d.-]+/)*?(\d+-[\d.]+)/\1:", os.path.realpath(b + "/device"))
            if m:
                lbl = _cap(["lsblk", "-no", "LABEL", "/dev/" + os.path.basename(b)]).replace("\n", " ").strip()
                disks[m.group(1)] = "%s%s" % (os.path.basename(b), " " + lbl if lbl else "")
        for dev in sorted(glob.glob("/sys/bus/usb/devices/[0-9]*")):
            if ":" in os.path.basename(dev):
                continue
            prod = _read(dev + "/product")
            if not prod or "Host Controller" in prod:
                continue
            spd = _read(dev + "/speed")
            ver = _read(dev + "/version")
            maxc = ""
            # what the port could do: the root hub's speed on that bus
            bus = os.path.basename(dev).split("-")[0]
            hub = _read("/sys/bus/usb/devices/usb%s/speed" % bus)
            if hub and spd and float(hub) > float(spd) and float(spd) >= 480:
                maxc = "  <- port supports %s; device runs slower (cable/enclosure/port?)" % _USB_SPEED.get(hub, hub + " Mb/s")
            disk = disks.get(os.path.basename(dev))
            rows.append("  %-9s %-38s %-22s usb%s%s%s" % (os.path.basename(dev), (_read(dev + "/manufacturer") + " " + prod).strip()[:38],
                                                       _USB_SPEED.get(spd, spd + " Mb/s"), ver.strip(),
                                                       "  [disk %s]" % disk if disk else "", maxc))
        out.append("== USB devices (link speed) ==\n" + ("\n".join(rows) or "  none"))
    if want("pci"):
        lines = _cap(["lspci", "-k"]).splitlines()
        keep, cur = [], ""
        for l in lines:
            if not l.startswith(("\t", " ")):
                cur = l
                if re.search(r"VGA|3D|Display|Ethernet|Network|Audio|USB|SATA|NVMe|Non-Volatile|RAID", l):
                    keep.append("  " + l[:120])
                else:
                    cur = ""
            elif cur and "driver in use" in l.lower():
                keep.append("      " + l.strip())
        out.append("== PCI (GPU, network, audio, storage, USB controllers + drivers) ==\n" + ("\n".join(keep) or "  lspci not available"))
    if want("disks"):
        out.append("== disks ==\n" + _cap(["lsblk", "-o", "NAME,SIZE,TYPE,TRAN,MODEL,FSTYPE,LABEL,MOUNTPOINT", "-e", "7"]))
        sm = []
        if _have("smartctl"):
            for dev in sorted(glob.glob("/dev/nvme[0-9]n1") + glob.glob("/dev/sd[a-z]")):
                r = _cap(["sudo", "-n", "smartctl", "-H", dev], 15)
                m = re.search(r"(overall-health.*|SMART Health Status.*)", r)
                sm.append("  %s: %s" % (dev, m.group(1) if m else "needs root (sudo smartctl -H %s)" % dev))
        out.append("disk health (SMART): " + ("\n" + "\n".join(sm) if sm else "smartctl not installed (apt install smartmontools)"))
    if want("sensors"):
        s = _cap(["sensors"]) if _have("sensors") else ""
        if not s:
            temps = []
            for z in glob.glob("/sys/class/hwmon/hwmon*"):
                name = _read(z + "/name")
                for t in glob.glob(z + "/temp*_input"):
                    v = _read(t)
                    if v.isdigit():
                        temps.append("  %s %s: %.0f°C" % (name, _read(t.replace("_input", "_label"), os.path.basename(t)), int(v) / 1000))
            s = "\n".join(temps)
        out.append("== temperatures / fans ==\n" + (s or "  none readable"))
    if want("gpu"):
        g = _cap(["nvidia-smi", "--query-gpu=name,driver_version,temperature.gpu,utilization.gpu,memory.used,memory.total,power.draw,pcie.link.gen.current,pcie.link.width.current",
                  "--format=csv"]) if _have("nvidia-smi") else ""
        out.append("== GPU ==\n" + (g or _cap(["lspci", "-d", "::0300"]) or "  no NVIDIA tools; see PCI above"))
    if want("memory"):
        mi = _read("/proc/meminfo")
        tot = re.search(r"MemTotal:\s+(\d+)", mi)
        av = re.search(r"MemAvailable:\s+(\d+)", mi)
        sw = re.search(r"SwapTotal:\s+(\d+)", mi)
        out.append("== memory ==\n  total %.1f GB, available %.1f GB, swap %.1f GB" % tuple(
            int(x.group(1)) / 2**20 if x else 0 for x in (tot, av, sw)))
    if want("errors"):
        k = _cap(["journalctl", "-k", "-b", "-p", "warning", "--no-pager", "-o", "short-monotonic", "-n", "40"])
        out.append("== kernel warnings this boot (hardware errors, USB resets, I/O errors) ==\n" +
                   (k if k and "No journal" not in k else "  none (or the kernel log needs the adm group / root)"))
    return "\n\n".join(out) or "Unknown area %r. Use: all, board, usb, pci, disks, sensors, gpu, memory, errors." % area


def _hw_win(area):
    parts = {
        "board": "'== board =='; $b=Get-CimInstance Win32_BaseBoard; $bi=Get-CimInstance Win32_BIOS; '{0} {1}, BIOS {2}' -f $b.Manufacturer,$b.Product,$bi.SMBIOSBIOSVersion",
        "usb": "'== USB devices =='; Get-PnpDevice -PresentOnly -Class USB,DiskDrive,HIDClass | Select-Object -First 40 | ForEach-Object { '  {0}  [{1}]' -f $_.FriendlyName,$_.Status }",
        "pci": "'== devices with problems =='; Get-PnpDevice -PresentOnly | Where-Object Status -ne 'OK' | ForEach-Object { '  {0} [{1}] {2}' -f $_.FriendlyName,$_.Status,$_.Class }",
        "disks": "'== disks =='; Get-PhysicalDisk | ForEach-Object { '  {0} {1:N0} GB {2} {3} health {4}' -f $_.FriendlyName,($_.Size/1GB),$_.BusType,$_.MediaType,$_.HealthStatus }; Get-Volume | Where-Object DriveLetter | ForEach-Object { '  {0}: {1} {2} {3:N1}/{4:N1} GB free' -f $_.DriveLetter,$_.FileSystemLabel,$_.FileSystem,($_.SizeRemaining/1GB),($_.Size/1GB) }",
        "sensors": "'== temperatures =='; Get-CimInstance -Namespace root/wmi MSAcpi_ThermalZoneTemperature | ForEach-Object { '  {0:N0} C' -f ($_.CurrentTemperature/10-273.15) }",
        "gpu": "'== GPU =='; Get-CimInstance Win32_VideoController | ForEach-Object { '  {0} driver {1}' -f $_.Name,$_.DriverVersion }; if (Get-Command nvidia-smi) { nvidia-smi --query-gpu=name,temperature.gpu,utilization.gpu,memory.used,memory.total --format=csv }",
        "memory": "'== memory =='; $o=Get-CimInstance Win32_OperatingSystem; '  total {0:N1} GB, free {1:N1} GB' -f ($o.TotalVisibleMemorySize/1MB),($o.FreePhysicalMemory/1MB)",
        "errors": "'== hardware errors (System log, 7 days) =='; Get-WinEvent -FilterHashtable @{LogName='System';Level=1,2,3;StartTime=(Get-Date).AddDays(-7)} -MaxEvents 400 | Where-Object { $_.ProviderName -match 'disk|Ntfs|WHEA|USB|storahci|stornvme|nvlddmkm|Kernel-Power' } | Select-Object -First 20 | ForEach-Object { '  {0:MM-dd HH:mm} {1} {2}: {3}' -f $_.TimeCreated,$_.ProviderName,$_.Id,(($_.Message -split \"`n\")[0]) }",
    }
    keys = list(parts) if area == "all" else [area] if area in parts else []
    if not keys:
        return "Unknown area %r. Use: all, %s." % (area, ", ".join(parts))
    return _ps("; ''; ".join(parts[k] for k in keys)) or "PowerShell gave no output."


# ---------------------------------------------------------------------- network
def network(target="", probes=True):
    return _net_win(target, probes) if IS_WIN else _net_linux(target, probes)


def _tcp(host, port, timeout=3):
    t = time.time()
    try:
        with socket.create_connection((host, int(port)), timeout=timeout):
            return "open (%.0f ms)" % ((time.time() - t) * 1000)
    except OSError as e:
        return "FAILED (%s)" % (e.strerror or e.__class__.__name__)


def _net_linux(target, probes):
    out = ["== interfaces ==", _cap(["ip", "-br", "addr"]) or "ip not available"]
    route = _cap(["ip", "route"])
    out += ["== routes ==", route]
    gw = re.search(r"default via (\S+) dev (\S+)", route)
    vpn = [l.split()[0] for l in _cap(["ip", "-br", "link"]).splitlines() if re.match(r"(tun|wg|proton|tailscale|nordlynx|ppp)", l)]
    out.append("VPN interfaces: %s" % (", ".join(vpn) or "none"))
    dns = _cap(["resolvectl", "dns"]) if _have("resolvectl") else ""
    out += ["== DNS servers ==", dns or "\n".join(l for l in _read("/etc/resolv.conf").splitlines() if l.startswith("nameserver"))]
    if _have("nmcli"):
        out += ["== NetworkManager ==", _cap(["nmcli", "-t", "-f", "DEVICE,TYPE,STATE,CONNECTION", "device"])]
    if not probes:
        out.append("(active tests skipped: Lain is offline - the user didn't allow network access)")
        return "\n".join(out)
    out.append("== tests ==")
    if gw:
        p = _cap(["ping", "-c", "2", "-W", "2", gw.group(1)], 10)
        loss = re.search(r"(\d+)% packet loss", p)
        rtt = re.search(r"= [\d.]+/([\d.]+)/", p)
        out.append("router %s: %s" % (gw.group(1), ("%s%% loss, avg %s ms" % (loss.group(1), rtt.group(1) if rtt else "?"))
                                      if loss else "no reply / ping not available"))
    t = time.time()
    try:
        socket.setdefaulttimeout(5)
        ip = socket.gethostbyname("example.com")
        out.append("DNS lookup example.com: %s (%.0f ms)" % (ip, (time.time() - t) * 1000))
    except OSError as e:
        out.append("DNS lookup example.com: FAILED (%s)" % e)
    finally:
        socket.setdefaulttimeout(None)
    out.append("internet TCP 1.1.1.1:443: %s" % _tcp("1.1.1.1", 443))
    if target:
        host, _, port = target.partition(":")
        out.append("%s: %s" % (target, _tcp(host, port or 443, 5)))
    return "\n".join(out)


def _net_win(target, probes):
    s = ("'== interfaces =='; Get-NetIPConfiguration | ForEach-Object { '  {0}: {1} gw {2} dns {3}' -f $_.InterfaceAlias,"
         "($_.IPv4Address.IPAddress -join ','),($_.IPv4DefaultGateway.NextHop -join ','),($_.DNSServer.ServerAddresses -join ',') };"
         "'VPN adapters: ' + ((Get-NetAdapter | Where-Object { $_.InterfaceDescription -match 'TAP|WireGuard|VPN|Tunnel|Wintun' } | ForEach-Object Name) -join ', ')")
    if probes:
        s += ("; '== tests =='; $g=(Get-NetIPConfiguration | Where-Object IPv4DefaultGateway | Select-Object -First 1).IPv4DefaultGateway.NextHop;"
              "if ($g) { 'router {0}: {1}' -f $g, $(if (Test-Connection $g -Count 2 -Quiet) { 'replies' } else { 'no reply' }) };"
              "try { 'DNS example.com: ' + (Resolve-DnsName example.com -Type A -QuickTimeout | Select-Object -First 1).IPAddress } catch { 'DNS: FAILED' };"
              "'internet TCP 1.1.1.1:443: ' + (Test-NetConnection 1.1.1.1 -Port 443 -WarningAction SilentlyContinue).TcpTestSucceeded")
    out = _ps(s)
    if target and probes:
        host, _, port = target.partition(":")
        out += "\n%s: %s" % (target, _tcp(host, port or 443, 5))
    return out or "PowerShell gave no output."


# ---------------------------------------------------------------------- packages
def package(name):
    name = (name or "").strip()
    if not name:
        return "Error: give a package name, a command name or a file path."
    return _pkg_win(name) if IS_WIN else _pkg_linux(name)


def _pkg_linux(name):
    out = []
    path = os.path.expanduser(name)
    if "/" in name or os.path.exists(path):
        real = os.path.realpath(path)
        out.append("path: %s%s" % (path, " -> " + real if real != path else ""))
        if "/snap/" in real:
            out.append("installed by: snap (%s)" % real.split("/snap/")[1].split("/")[0])
        elif "/flatpak/" in real:
            out.append("installed by: flatpak")
        elif real.lower().endswith(".appimage"):
            out.append("an AppImage (self-contained, not managed by a package manager)")
        alt = re.sub(r"^/usr/(s?bin|lib)/", r"/\1/", real)          # merged /usr: dpkg may know it as /bin/...
        for tool, args in (("dpkg", ["-S", real]), ("rpm", ["-qf", real]), ("pacman", ["-Qo", real])):
            if _have(tool):
                r = _cap([tool] + args)
                if tool == "dpkg" and "no path found" in r and alt != real:
                    r = _cap([tool, "-S", alt])
                out.append("%s: %s" % (tool, r or "not owned by any package (installed by hand, pip, or a script)"))
                m = re.match(r"^([\w.+:-]+?)(:\w+)?: ", r)
                if m:
                    name = m.group(1)
                break
        if not re.match(r"^[\w.+:-]+$", name):
            return "\n".join(out)
    exe = shutil.which(name)
    if exe and not any(l.startswith("path:") for l in out):
        real = os.path.realpath(exe)
        out.append("command %s -> %s" % (name, real))
        owner = _cap(["dpkg", "-S", real]) if _have("dpkg") else ""
        if "no path found" in owner:
            owner = _cap(["dpkg", "-S", re.sub(r"^/usr/(s?bin|lib)/", r"/\1/", real)])
        m = re.match(r"^([\w.+:-]+?)(:\w+)?: ", owner)
        if m and m.group(1) != name:
            out.append("provided by package: %s" % m.group(1))
            name = m.group(1)
    if _have("dpkg-query"):
        st = _cap(["dpkg-query", "-W", "-f=${Status}|${Version}|${Installed-Size}|${binary:Summary}", name])
        if "install ok installed" in st:
            _, ver, size, summ = (st.split("|") + ["", "", "", ""])[:4]
            manual = name in _cap(["apt-mark", "showmanual"]).split()
            out.append("installed: %s %s (%s KB) - %s; %s" % (name, ver, size, summ,
                                                             "installed on purpose" if manual else "pulled in as a dependency"))
        else:
            out.append("not installed as a .deb package")
        pol = _cap(["apt-cache", "policy", name])
        if pol:
            out.append("apt policy:\n" + "\n".join("  " + l.strip() for l in pol.splitlines()[1:8]))
        if "install ok installed" in st:
            rd = _cap(["apt-cache", "rdepends", "--installed", name]).splitlines()[2:14]
            if rd:
                out.append("installed packages that depend on it: " + ", ".join(sorted({x.strip(" |") for x in rd})))
            sim = _cap(["apt-get", "-s", "remove", name])
            gone = re.findall(r"^Remv (\S+)", sim, re.M)
            out.append("removing it would also remove: %s" % (", ".join(g for g in gone if g != name) or "nothing else"))
        elif pol and "Candidate: (none)" not in pol:
            sim = _cap(["apt-get", "-s", "install", name])
            new = re.findall(r"^Inst (\S+)", sim, re.M)
            out.append("installing it would add: %s" % (", ".join(new) or "?"))
    for tool, args, label in (("snap", ["list", name], "snap"), ("flatpak", ["info", name], "flatpak")):
        if _have(tool):
            r = _cap([tool] + args)
            if r and "error" not in r.lower() and "not installed" not in r.lower():
                out.append("%s:\n  %s" % (label, r.replace("\n", "\n  ")[:500]))
    for py in ("python3",):
        if _have(py):
            r = _cap([py, "-m", "pip", "show", name], 20)
            if r.startswith("Name:"):
                out.append("pip (%s): %s" % (py, " · ".join(l for l in r.splitlines() if l.split(":")[0] in ("Version", "Location", "Required-by"))))
    return "\n".join(out) or "Nothing found for %r." % name


def _pkg_win(name):
    n = name.replace("'", "''")
    return _ps(
        "$n='%s'; if (Test-Path $n) { $f=Get-Item $n; 'file: ' + $f.FullName; 'version: ' + $f.VersionInfo.ProductName + ' ' + $f.VersionInfo.ProductVersion + ' by ' + $f.VersionInfo.CompanyName };"
        "'== installed programs matching =='; Get-ItemProperty HKLM:\\Software\\Microsoft\\Windows\\CurrentVersion\\Uninstall\\*,HKLM:\\Software\\WOW6432Node\\Microsoft\\Windows\\CurrentVersion\\Uninstall\\*,HKCU:\\Software\\Microsoft\\Windows\\CurrentVersion\\Uninstall\\* |"
        " Where-Object { $_.DisplayName -like \"*$n*\" } | ForEach-Object { '  {0} {1} ({2}) installed {3}' -f $_.DisplayName,$_.DisplayVersion,$_.Publisher,$_.InstallDate };"
        "'== Store apps =='; Get-AppxPackage \"*$n*\" | ForEach-Object { '  {0} {1}' -f $_.Name,$_.Version };"
        "if (Get-Command winget) { '== winget =='; winget list --name $n --accept-source-agreements 2>$null | Select-Object -Last 5 };"
        "$c=Get-Command $n -ErrorAction SilentlyContinue; if ($c) { 'command: ' + $c.Source }" % n) or "Nothing found."


# ---------------------------------------------------------------------- measure
def _cpu_times():
    f = _read("/proc/stat").split("\n", 1)[0].split()[1:]
    v = [int(x) for x in f]
    return sum(v), v[3] + (v[4] if len(v) > 4 else 0)


def _pids(name):
    if name.isdigit():
        return [int(name)]
    exact, loose, me = [], [], {os.getpid(), os.getppid()}
    for d in os.listdir("/proc"):
        if d.isdigit() and int(d) not in me:
            try:
                comm = _read("/proc/%s/comm" % d)
                argv = open("/proc/%s/cmdline" % d, "rb").read().split(b"\0")
                a0 = os.path.basename(argv[0].decode("utf-8", "replace")) if argv and argv[0] else ""
                if comm == name or a0 == name:
                    exact.append(int(d))
                elif len(name) > 3 and name.lower() in (comm + " " + a0).lower():
                    loose.append(int(d))
            except (OSError, ValueError):
                pass
    return exact or loose


def _proc_sample(pids):
    ticks, rss = 0, 0
    for p in pids:
        try:
            f = open("/proc/%d/stat" % p).read().rsplit(")", 1)[1].split()
            ticks += int(f[11]) + int(f[12])
            rss += int(f[21]) * os.sysconf("SC_PAGE_SIZE")
        except (OSError, ValueError, IndexError):
            pass
    return ticks, rss


def _stats(vals, unit):
    if not vals:
        return "no samples"
    s = "min %.4g · avg %.4g · max %.4g %s" % (min(vals), statistics.mean(vals), max(vals), unit)
    if len(vals) > 2:
        s += " · stdev %.3g" % statistics.pstdev(vals)
    return s


def measure_preset(what, seconds=10, interval=1.0, stop=None):
    """cpu | process:NAME|PID | gpu | dir:PATH | mem. Returns text with stats and the raw samples."""
    seconds = max(1, min(float(seconds or 10), 600))
    interval = max(0.1, min(float(interval or 1), 60))
    kind, _, arg = (what or "").partition(":")
    kind = kind.strip().lower()
    if IS_WIN and kind in ("cpu", "process", "mem"):
        return _measure_win(kind, arg, seconds, interval)
    samples, t_end = [], time.time() + seconds
    hz = os.sysconf("SC_CLK_TCK") if not IS_WIN else 100
    if kind == "cpu":
        prev = _cpu_times()
        while time.time() < t_end and not (stop and stop()):
            time.sleep(interval)
            cur = _cpu_times()
            dt, di = cur[0] - prev[0], cur[1] - prev[1]
            samples.append(100.0 * (dt - di) / dt if dt else 0)
            prev = cur
        return "whole-system CPU busy %% over %ds (%d samples): %s\nsamples: %s" % (
            seconds, len(samples), _stats(samples, "%"), " ".join("%.1f" % x for x in samples[:120]))
    if kind == "process":
        pids = _pids(arg.strip())
        if not pids:
            return "No running process matches %r." % arg
        prev, t0 = _proc_sample(pids), time.time()
        rss = []
        while time.time() < t_end and not (stop and stop()):
            time.sleep(interval)
            cur, t1 = _proc_sample(pids), time.time()
            samples.append(100.0 * (cur[0] - prev[0]) / hz / (t1 - t0))
            rss.append(cur[1] / 2**20)
            prev, t0 = cur, t1
        return ("process %s (pids %s) over %ds: CPU %s (100%% = one core)\nmemory (RSS): %s\nCPU samples: %s" % (
            arg, ",".join(map(str, pids[:10])), seconds, _stats(samples, "%"), _stats(rss, "MB"),
            " ".join("%.1f" % x for x in samples[:120])))
    if kind == "gpu":
        if not _have("nvidia-smi"):
            return "nvidia-smi not found."
        util, mem, temp, pw = [], [], [], []
        while time.time() < t_end and not (stop and stop()):
            r = _cap(["nvidia-smi", "--query-gpu=utilization.gpu,memory.used,temperature.gpu,power.draw",
                      "--format=csv,noheader,nounits"], 10).split("\n")[0].split(",")
            try:
                util.append(float(r[0])); mem.append(float(r[1])); temp.append(float(r[2])); pw.append(float(r[3]))
            except (ValueError, IndexError):
                pass
            time.sleep(interval)
        return "GPU over %ds: utilization %s\nVRAM used %s\ntemperature %s\npower %s" % (
            seconds, _stats(util, "%"), _stats(mem, "MiB"), _stats(temp, "°C"), _stats(pw, "W"))
    if kind == "dir":
        p = os.path.expanduser(arg.strip())
        if not os.path.isdir(p):
            return "No such folder: %s" % p

        def snap():
            n, size = 0, 0
            for dp, _, fs in os.walk(p):
                for f in fs:
                    try:
                        size += os.path.getsize(os.path.join(dp, f))
                        n += 1
                    except OSError:
                        pass
            return n, size
        a, t0 = snap(), time.time()
        while time.time() < t_end and not (stop and stop()):
            time.sleep(min(interval, max(0, t_end - time.time())))
        b, t1 = snap(), time.time()
        mins = (t1 - t0) / 60
        return "folder %s over %.0fs: files %d -> %d (%+.1f per minute), size %s -> %s (%+.1f KB per minute)" % (
            p, t1 - t0, a[0], b[0], (b[0] - a[0]) / mins, a[1], b[1], (b[1] - a[1]) / 1024 / mins)
    if kind == "mem":
        while time.time() < t_end and not (stop and stop()):
            av = re.search(r"MemAvailable:\s+(\d+)", _read("/proc/meminfo"))
            samples.append(int(av.group(1)) / 2**20 if av else 0)
            time.sleep(interval)
        return "available memory over %ds: %s" % (seconds, _stats(samples, "GB"))
    return "Unknown measurement %r. Use cpu, mem, gpu, process:NAME_OR_PID, dir:PATH - or command + pattern." % what


def _measure_win(kind, arg, seconds, interval):
    n = max(1, int(seconds / interval))
    if kind == "cpu":
        s = "$v=@(); 1..%d | %% { $v += (Get-CimInstance Win32_Processor | Measure-Object LoadPercentage -Average).Average; Start-Sleep -Milliseconds %d }; $v -join ' '" % (n, interval * 1000)
        label, unit = "whole-system CPU", "%"
    elif kind == "mem":
        s = "$v=@(); 1..%d | %% { $v += [math]::Round((Get-CimInstance Win32_OperatingSystem).FreePhysicalMemory/1MB,2); Start-Sleep -Milliseconds %d }; $v -join ' '" % (n, interval * 1000)
        label, unit = "free memory", "GB"
    else:
        a = arg.replace("'", "''")
        s = ("$p=if ('%s' -match '^\\d+$') { Get-Process -Id %s } else { Get-Process -Name '%s' }; $c=[Environment]::ProcessorCount; $v=@();"
             "$a=($p | Measure-Object CPU -Sum).Sum; $t=Get-Date; 1..%d | %% { Start-Sleep -Milliseconds %d; $p=$p | %% { Get-Process -Id $_.Id };"
             "$b=($p | Measure-Object CPU -Sum).Sum; $n=Get-Date; $v += [math]::Round(100*($b-$a)/($n-$t).TotalSeconds,1); $a=$b; $t=$n }; $v -join ' '") % (
            a, a if a.isdigit() else "0", a, n, interval * 1000)
        label, unit = "process %s CPU (100%% = one core)" % arg, "%"
    vals = [float(x) for x in _ps(s, timeout=seconds + 60).split() if re.match(r"^[\d.]+$", x)]
    return "%s over %ds: %s\nsamples: %s" % (label, seconds, _stats(vals, unit), " ".join("%g" % v for v in vals[:120]))


def parse_number(text, pattern=""):
    if pattern:
        m = re.search(pattern, text)
        if not m:
            return None
        s = m.group(1) if m.groups() else m.group(0)
    else:
        m = re.search(r"-?\d+(?:\.\d+)?", text)
        if not m:
            return None
        s = m.group(0)
    try:
        return float(s)
    except ValueError:
        return None


# ---------------------------------------------------------------------- screen
def screenshot(dest):
    """Save a screenshot of the whole screen to dest (PNG). Returns (ok, message)."""
    if IS_WIN:
        p = dest.replace("'", "''")
        r = _ps("Add-Type -AssemblyName System.Windows.Forms,System.Drawing; $b=[System.Windows.Forms.SystemInformation]::VirtualScreen;"
                "$i=New-Object System.Drawing.Bitmap $b.Width,$b.Height; $g=[System.Drawing.Graphics]::FromImage($i);"
                "$g.CopyFromScreen($b.Left,$b.Top,0,0,$i.Size); $i.Save('%s',[System.Drawing.Imaging.ImageFormat]::Png); 'ok'" % p, 30)
        return (os.path.isfile(dest), "saved" if os.path.isfile(dest) else "screenshot failed: %s" % r)
    d = os.path.dirname(dest)
    wayland = os.environ.get("WAYLAND_DISPLAY") or os.environ.get("XDG_SESSION_TYPE") == "wayland"
    cands = []
    if _have("cosmic-screenshot"):
        cands.append(["cosmic-screenshot", "--interactive=false", "--modal=false", "--notify=false", "--save-dir", d])
    if wayland and _have("grim"):
        cands.append(["grim", dest])
    if _have("gnome-screenshot"):
        cands.append(["gnome-screenshot", "-f", dest])
    if _have("spectacle"):
        cands.append(["spectacle", "-b", "-n", "-f", "-o", dest])
    if _have("xfce4-screenshooter"):
        cands.append(["xfce4-screenshooter", "-f", "-s", dest])
    if not wayland and _have("scrot"):
        cands.append(["scrot", "-o", dest])
    if not wayland and _have("import"):
        cands.append(["import", "-window", "root", dest])
    if not cands:
        return False, "no screenshot tool found (install grim, gnome-screenshot, spectacle or scrot)"
    for argv in cands:
        before = set(os.listdir(d))
        try:
            r = subprocess.run(argv, capture_output=True, text=True, timeout=30, stdin=subprocess.DEVNULL)
        except (OSError, subprocess.SubprocessError):
            continue
        if os.path.isfile(dest) and os.path.getsize(dest) > 0:
            return True, "saved with %s" % argv[0]
        new = [f for f in set(os.listdir(d)) - before if f.lower().endswith(".png")]
        if new:                                   # tools that pick their own file name
            os.replace(os.path.join(d, new[0]), dest)
            return True, "saved with %s" % argv[0]
    return False, "the screenshot tools failed (%s)" % ", ".join(c[0] for c in cands)


def crop_zoom(src, dest, x, y, w, h, scale=2.0):
    """Crop a region (fractions 0-1 of the image) and enlarge it. Returns (ok, message)."""
    for v in (x, y, w, h):
        if not 0 <= v <= 1:
            return False, "x, y, w, h are fractions of the image between 0 and 1"
    w, h = min(w, 1 - x), min(h, 1 - y)
    scale = max(1.0, min(float(scale or 2), 4.0))
    if IS_WIN:
        r = _ps("Add-Type -AssemblyName System.Drawing; $s=[System.Drawing.Image]::FromFile('%s'); "
                "$r=New-Object System.Drawing.Rectangle ([int]($s.Width*%f)),([int]($s.Height*%f)),([int]($s.Width*%f)),([int]($s.Height*%f));"
                "$o=New-Object System.Drawing.Bitmap ([int]($r.Width*%f)),([int]($r.Height*%f)); $g=[System.Drawing.Graphics]::FromImage($o);"
                "$g.InterpolationMode='HighQualityBicubic'; $g.DrawImage($s,(New-Object System.Drawing.Rectangle 0,0,$o.Width,$o.Height),$r,'Pixel');"
                "$o.Save('%s',[System.Drawing.Imaging.ImageFormat]::Png); 'ok'" % (src.replace("'", "''"), x, y, w, h, scale, scale,
                                                                                  dest.replace("'", "''")), 60)
        return os.path.isfile(dest), r
    if _have("ffmpeg"):
        vf = "crop=iw*%f:ih*%f:iw*%f:ih*%f,scale=iw*%f:-1:flags=lanczos" % (w, h, x, y, scale)
        r = _cap(["ffmpeg", "-loglevel", "error", "-y", "-i", src, "-vf", vf, "-frames:v", "1", dest], 60)
        if os.path.isfile(dest):
            return True, "ok"
        return False, "ffmpeg failed: %s" % r[:300]
    for magick in ("magick", "convert"):
        if _have(magick):
            ident = _cap(["magick", "identify", "-format", "%w %h", src] if magick == "magick" else
                         ["identify", "-format", "%w %h", src]).split()
            if len(ident) != 2:
                return False, "ImageMagick couldn't read the image"
            W, H = int(ident[0]), int(ident[1])
            geo = "%dx%d+%d+%d" % (W * w, H * h, W * x, H * y)
            r = _cap([magick, src, "-crop", geo, "+repage", "-resize", "%d%%" % (scale * 100), dest], 60)
            return os.path.isfile(dest), r or "ok"
    return False, "zoom needs ffmpeg or ImageMagick (sudo apt install ffmpeg)"
