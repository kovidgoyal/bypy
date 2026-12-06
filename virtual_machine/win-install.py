#!/usr/bin/env python3
"""Install Windows 11 under QEMU with a hands-off autounattend.xml answer file.

Standalone, standard-library only. Detects the host and installs the matching
Windows build:

  * macOS on Apple Silicon (arm64)  -> Windows 11 ARM64, qemu-system-aarch64 + HVF
  * Linux on x86_64 (amd64)         -> Windows 11 x64,   qemu-system-x86_64  + KVM

The Windows install ISO is found automatically in /tmp by pattern (override with
--iso). The virtio-win driver ISO is downloaded on first run if missing.

WARNING: booting the installer WIPES the VM system disk.
"""

import argparse
import base64
import glob
import os
import platform
import shlex
import shutil
import ssl
import subprocess
import sys
import urllib.request
from pathlib import Path
from xml.sax.saxutils import escape


def download(url, dest):
    """Download url to dest, verifying TLS certs.

    The python.org macOS build ships without a populated CA bundle unless the
    "Install Certificates.command" step was run, which makes every https fetch
    fail with CERTIFICATE_VERIFY_FAILED. Fall back to the certifi bundle (pip
    installs it widely) so downloads work without repairing the interpreter.
    """
    ctx = ssl.create_default_context()
    paths = ctx.cert_store_stats()
    if not paths.get("x509"):  # default store is empty -> try certifi
        try:
            import certifi

            ctx = ssl.create_default_context(cafile=certifi.where())
        except ImportError:
            pass
    with urllib.request.urlopen(url, context=ctx) as resp, open(dest, "wb") as fh:
        shutil.copyfileobj(resp, fh)


# --- Host / architecture detection -------------------------------------------

SYSTEM = platform.system()
MACHINE = platform.machine().lower()

if SYSTEM == "Darwin" and MACHINE in ("arm64", "aarch64"):
    ARCH = "arm64"
elif SYSTEM == "Linux" and MACHINE in ("x86_64", "amd64"):
    ARCH = "amd64"
else:
    sys.exit(f"Unsupported host: {SYSTEM}/{MACHINE}. This script supports macOS/arm64 and Linux/x86_64.")

# Per-architecture settings.
if ARCH == "arm64":
    QEMU_BIN = "qemu-system-aarch64"
    PROC_ARCH = "arm64"  # unattend component processorArchitecture
    DRIVER_ARCH = "ARM64"  # folder name inside the virtio-win ISO
    ACCEL = "hvf"
    # Windows 11 ARM64 install ISOs in /tmp.
    ISO_PATTERNS = ["Windows11*arm64*.iso", "Win11*arm64*.iso", "*arm64*.iso"]
    DISPLAY_DEFAULT = "cocoa"
else:  # amd64
    QEMU_BIN = "qemu-system-x86_64"
    PROC_ARCH = "amd64"
    DRIVER_ARCH = "amd64"
    ACCEL = "kvm"
    # Microsoft names x64 ISOs with "x64"; accept amd64 too.
    ISO_PATTERNS = ["Windows11*x64*.iso", "Windows11*amd64*.iso", "Win11*x64*.iso", "*x64*.iso"]
    DISPLAY_DEFAULT = "gtk"


# --- Firmware discovery ------------------------------------------------------


def find_firmware():
    """Return (code_fd, vars_template_fd) UEFI firmware paths for this host."""
    if ARCH == "arm64":
        try:
            prefix = subprocess.check_output(["brew", "--prefix", "qemu"], text=True).strip()
        except (subprocess.CalledProcessError, FileNotFoundError):
            sys.exit("Could not run `brew --prefix qemu`; is QEMU installed via Homebrew?")
        share = Path(prefix) / "share" / "qemu"
        code = share / "edk2-aarch64-code.fd"
        vars_tmpl = share / "edk2-arm-vars.fd"
        if not code.is_file() or not vars_tmpl.is_file():
            sys.exit(f"UEFI firmware not found under {share}")
        return str(code), str(vars_tmpl)

    # amd64: OVMF ships in different places across distros.
    candidates = [
        ("/usr/share/OVMF/OVMF_CODE.fd", "/usr/share/OVMF/OVMF_VARS.fd"),
        ("/usr/share/OVMF/OVMF_CODE_4M.fd", "/usr/share/OVMF/OVMF_VARS_4M.fd"),
        ("/usr/share/edk2/ovmf/OVMF_CODE.fd", "/usr/share/edk2/ovmf/OVMF_VARS.fd"),
        ("/usr/share/edk2-ovmf/x64/OVMF_CODE.fd", "/usr/share/edk2-ovmf/x64/OVMF_VARS.fd"),
        ("/usr/share/qemu/OVMF_CODE.fd", "/usr/share/qemu/OVMF_VARS.fd"),
    ]
    for code, vars_tmpl in candidates:
        if os.path.isfile(code) and os.path.isfile(vars_tmpl):
            return code, vars_tmpl
    sys.exit("OVMF UEFI firmware not found. Install it (e.g. `apt install ovmf` or `dnf install edk2-ovmf`) or point the script at the files.")


# --- Install ISO discovery ---------------------------------------------------


def find_install_iso(explicit, search_dir):
    if explicit:
        if not os.path.isfile(explicit):
            sys.exit(f"ISO not found: {explicit}")
        return explicit
    matches = []
    for pat in ISO_PATTERNS:
        matches.extend(glob.glob(os.path.join(search_dir, pat)))
        matches.extend(glob.glob(os.path.join(search_dir, pat.lower())))
    matches = sorted(set(matches), key=os.path.getmtime, reverse=True)
    if not matches:
        sys.exit(f"No Windows {ARCH} install ISO found in {search_dir} (patterns: {', '.join(ISO_PATTERNS)}). Use --iso to specify one.")
    if len(matches) > 1:
        print("Multiple ISOs matched; using the newest:")
        for m in matches:
            print(f"  {'->' if m == matches[0] else '  '} {m}")
    return matches[0]


# --- Unattend ISO builder ----------------------------------------------------


def build_iso(src_dir, out_iso, label="UNATTEND"):
    if os.path.exists(out_iso):
        os.remove(out_iso)
    if shutil.which("hdiutil"):  # macOS
        subprocess.check_call(
            [
                "hdiutil",
                "makehybrid",
                "-quiet",
                "-iso",
                "-joliet",
                "-default-volume-name",
                label,
                "-o",
                out_iso,
                src_dir,
            ]
        )
        return
    if shutil.which("xorriso"):
        subprocess.check_call(
            [
                "xorriso",
                "-as",
                "mkisofs",
                "-J",
                "-V",
                label,
                "-o",
                out_iso,
                src_dir,
            ]
        )
        return
    for tool in ("genisoimage", "mkisofs"):
        if shutil.which(tool):
            subprocess.check_call([tool, "-J", "-V", label, "-o", out_iso, src_dir])
            return
    sys.exit("No ISO authoring tool found (need hdiutil, xorriso, genisoimage or mkisofs).")


# --- Answer file (autounattend.xml) ------------------------------------------


def autounattend_xml(cfg):
    """Build the autounattend.xml text from cfg dict."""
    attrs = (
        f'processorArchitecture="{PROC_ARCH}" publicKeyToken="31bf3856ad364e35" '
        'language="neutral" versionScope="nonSxS" '
        'xmlns:wcm="http://schemas.microsoft.com/WMIConfig/2002/State"'
    )
    user = escape(cfg["username"])
    # Unattend passwords: base64(UTF-16LE(password + "Password")). Obfuscation only.
    pw_b64 = base64.b64encode((cfg["password"] + "Password").encode("utf-16-le")).decode()

    return f"""<?xml version="1.0" encoding="utf-8"?>
<unattend xmlns="urn:schemas-microsoft-com:unattend">
  <settings pass="windowsPE">
    <component name="Microsoft-Windows-International-Core-WinPE" {attrs}>
      <SetupUILanguage>
        <UILanguage>{cfg["ui_lang"]}</UILanguage>
      </SetupUILanguage>
      <InputLocale>{cfg["input_locale"]}</InputLocale>
      <SystemLocale>{cfg["ui_lang"]}</SystemLocale>
      <UILanguage>{cfg["ui_lang"]}</UILanguage>
      <UserLocale>{cfg["user_locale"]}</UserLocale>
    </component>
    <component name="Microsoft-Windows-Setup" {attrs}>
      <RunSynchronous>
        <RunSynchronousCommand wcm:action="add">
          <Order>1</Order>
          <Path>reg add HKLM\\SYSTEM\\Setup\\LabConfig /v BypassSecureBootCheck /t REG_DWORD /d 1 /f</Path>
        </RunSynchronousCommand>
        <RunSynchronousCommand wcm:action="add">
          <Order>2</Order>
          <Path>reg add HKLM\\SYSTEM\\Setup\\LabConfig /v BypassTPMCheck /t REG_DWORD /d 1 /f</Path>
        </RunSynchronousCommand>
      </RunSynchronous>
      <DiskConfiguration>
        <Disk wcm:action="add">
          <DiskID>0</DiskID>
          <WillWipeDisk>true</WillWipeDisk>
          <CreatePartitions>
            <CreatePartition wcm:action="add">
              <Order>1</Order>
              <Type>EFI</Type>
              <Size>{cfg["efi_mb"]}</Size>
            </CreatePartition>
            <CreatePartition wcm:action="add">
              <Order>2</Order>
              <Type>MSR</Type>
              <Size>{cfg["msr_mb"]}</Size>
            </CreatePartition>
            <CreatePartition wcm:action="add">
              <Order>3</Order>
              <Type>Primary</Type>
              <Size>{cfg["windows_mb"]}</Size>
            </CreatePartition>
            <CreatePartition wcm:action="add">
              <Order>4</Order>
              <Type>Primary</Type>
              <Extend>true</Extend>
            </CreatePartition>
          </CreatePartitions>
          <ModifyPartitions>
            <ModifyPartition wcm:action="add">
              <Order>1</Order>
              <PartitionID>1</PartitionID>
              <Format>FAT32</Format>
              <Label>System</Label>
            </ModifyPartition>
            <ModifyPartition wcm:action="add">
              <Order>2</Order>
              <PartitionID>2</PartitionID>
            </ModifyPartition>
            <ModifyPartition wcm:action="add">
              <Order>3</Order>
              <PartitionID>3</PartitionID>
              <Format>NTFS</Format>
              <Label>Windows</Label>
              <Letter>C</Letter>
            </ModifyPartition>
            <ModifyPartition wcm:action="add">
              <Order>4</Order>
              <PartitionID>4</PartitionID>
              <Format>NTFS</Format>
              <Label>Recovery</Label>
              <TypeID>DE94BBA4-06D1-4D40-A16A-BFD50179D6AC</TypeID>
            </ModifyPartition>
          </ModifyPartitions>
        </Disk>
      </DiskConfiguration>
      <ImageInstall>
        <OSImage>
          <InstallFrom>
            <MetaData wcm:action="add">
              <Key>/IMAGE/INDEX</Key>
              <Value>{cfg["image_index"]}</Value>
            </MetaData>
          </InstallFrom>
          <InstallTo>
            <DiskID>0</DiskID>
            <PartitionID>3</PartitionID>
          </InstallTo>
        </OSImage>
      </ImageInstall>
      <UserData>
        <ProductKey>
          <Key>{cfg["product_key"]}</Key>
          <WillShowUI>OnError</WillShowUI>
        </ProductKey>
        <AcceptEula>true</AcceptEula>
        <FullName>{user}</FullName>
      </UserData>
    </component>
  </settings>
  <settings pass="specialize">
    <component name="Microsoft-Windows-Shell-Setup" {attrs}>
      <ComputerName>{cfg["computer_name"]}</ComputerName>
      <TimeZone>{cfg["time_zone"]}</TimeZone>
    </component>
    <component name="Microsoft-Windows-Deployment" {attrs}>
      <RunSynchronous>
        <RunSynchronousCommand wcm:action="add">
          <Order>1</Order>
          <Description>Install virtio network and balloon drivers</Description>
          <Path>cmd.exe /c for %i in (D E F G H I J K L M N O P Q R S T U V W X Y Z) do @if exist %i:\\install-virtio.cmd call %i:\\install-virtio.cmd</Path>
        </RunSynchronousCommand>
        <RunSynchronousCommand wcm:action="add">
          <Order>2</Order>
          <Description>Apply post-install tweaks (power plan, no auto-update, no Search, long paths, firewall off)</Description>
          <Path>cmd.exe /c for %i in (D E F G H I J K L M N O P Q R S T U V W X Y Z) do @if exist %i:\\setup-tweaks.cmd call %i:\\setup-tweaks.cmd</Path>
        </RunSynchronousCommand>
      </RunSynchronous>
    </component>
  </settings>
  <settings pass="oobeSystem">
    <component name="Microsoft-Windows-International-Core" {attrs}>
      <InputLocale>{cfg["input_locale"]}</InputLocale>
      <SystemLocale>{cfg["ui_lang"]}</SystemLocale>
      <UILanguage>{cfg["ui_lang"]}</UILanguage>
      <UserLocale>{cfg["user_locale"]}</UserLocale>
    </component>
    <component name="Microsoft-Windows-Shell-Setup" {attrs}>
      <AutoLogon>
        <Enabled>true</Enabled>
        <Username>{user}</Username>
        <Password>
          <Value>{pw_b64}</Value>
          <PlainText>false</PlainText>
        </Password>
        <LogonCount>1</LogonCount>
      </AutoLogon>
      <FirstLogonCommands>
        <SynchronousCommand wcm:action="add">
          <Order>1</Order>
          <Description>Make automatic logon permanent (unattend AutoLogon is limited to LogonCount logons)</Description>
          <CommandLine>cmd.exe /c for %i in (D E F G H I J K L M N O P Q R S T U V W X Y Z) do @if exist %i:\\firstlogon.cmd call %i:\\firstlogon.cmd</CommandLine>
        </SynchronousCommand>
        <SynchronousCommand wcm:action="add">
          <Order>2</Order>
          <Description>Best-effort disable of Microsoft Defender after boot (log: Windows\\Temp\\defender-off.log)</Description>
          <CommandLine>cmd.exe /c for %i in (D E F G H I J K L M N O P Q R S T U V W X Y Z) do @if exist %i:\\disable-defender.cmd call %i:\\disable-defender.cmd</CommandLine>
        </SynchronousCommand>
        <SynchronousCommand wcm:action="add">
          <Order>3</Order>
          <Description>Install Cygwin and configure sshd (log: Windows\\Temp\\cygwin-install.log)</Description>
          <CommandLine>cmd.exe /c for %i in (D E F G H I J K L M N O P Q R S T U V W X Y Z) do @if exist %i:\\cygwin-install.cmd call %i:\\cygwin-install.cmd</CommandLine>
        </SynchronousCommand>
      </FirstLogonCommands>
      <OOBE>
        <HideEULAPage>true</HideEULAPage>
        <HideOEMRegistrationScreen>true</HideOEMRegistrationScreen>
        <HideOnlineAccountScreens>true</HideOnlineAccountScreens>
        <HideWirelessSetupInOOBE>true</HideWirelessSetupInOOBE>
        <ProtectYourPC>3</ProtectYourPC>
      </OOBE>
      <TimeZone>{cfg["time_zone"]}</TimeZone>
      <UserAccounts>
        <LocalAccounts>
          <LocalAccount wcm:action="add">
            <Name>{user}</Name>
            <DisplayName>{user}</DisplayName>
            <Group>Administrators</Group>
            <Password>
              <Value>{pw_b64}</Value>
              <PlainText>false</PlainText>
            </Password>
          </LocalAccount>
        </LocalAccounts>
      </UserAccounts>
    </component>
  </settings>
</unattend>
"""


# --- virtio driver install .cmd (CRLF) ---------------------------------------


def install_virtio_cmd():
    a = DRIVER_ARCH
    return (
        "@echo off\r\n"
        "setlocal\r\n"
        "set LOG=%SystemRoot%\\Temp\\virtio-install.log\r\n"
        "set VIRTIO=\r\n"
        f"for %%D in (D E F G H I J K L M N O P Q R S T U V W X Y Z) do if exist %%D:\\NetKVM\\w11\\{a}\\netkvm.inf set VIRTIO=%%D:\r\n"
        "if not defined VIRTIO (\r\n"
        '    echo virtio-win drive not found >> "%LOG%"\r\n'
        "    exit /b 1\r\n"
        ")\r\n"
        'echo Using virtio-win drive %VIRTIO% >> "%LOG%"\r\n'
        f'pnputil /add-driver %VIRTIO%\\NetKVM\\w11\\{a}\\netkvm.inf /install >> "%LOG%" 2>&1\r\n'
        f'pnputil /add-driver %VIRTIO%\\Balloon\\w11\\{a}\\balloon.inf /install >> "%LOG%" 2>&1\r\n'
        "rem GPU driver for the virtio-gpu display (staged for later; no such device during install)\r\n"
        f'pnputil /add-driver %VIRTIO%\\viogpudo\\w11\\{a}\\viogpudo.inf /install >> "%LOG%" 2>&1\r\n'
        "rem virtio-rng: host-backed entropy source\r\n"
        f'pnputil /add-driver %VIRTIO%\\viorng\\w11\\{a}\\viorng.inf /install >> "%LOG%" 2>&1\r\n'
        "rem virtio-serial: host/guest communication channel\r\n"
        f'pnputil /add-driver %VIRTIO%\\vioserial\\w11\\{a}\\vioser.inf /install >> "%LOG%" 2>&1\r\n'
        "rem pvpanic: reports guest crashes (BSOD) to QEMU\r\n"
        f'pnputil /add-driver %VIRTIO%\\pvpanic\\w11\\{a}\\pvpanic.inf /install >> "%LOG%" 2>&1\r\n'
        "rem Balloon service reports guest memory stats to QEMU\r\n"
        'if not exist "%ProgramFiles%\\Balloon" mkdir "%ProgramFiles%\\Balloon"\r\n'
        f'copy /y %VIRTIO%\\Balloon\\w11\\{a}\\blnsvr.exe "%ProgramFiles%\\Balloon\\" >> "%LOG%" 2>&1\r\n'
        '"%ProgramFiles%\\Balloon\\blnsvr.exe" -i >> "%LOG%" 2>&1\r\n'
        "rem VioGpu Resolution Service: viogpudo runs with FlexResolution, so the guest\r\n"
        "rem resolution follows the QEMU window only while this service (which launches\r\n"
        "rem viogpuap.exe in each session) is running. The INF copies only the .sys.\r\n"
        'if not exist "%ProgramFiles%\\VioGpu" mkdir "%ProgramFiles%\\VioGpu"\r\n'
        f'copy /y %VIRTIO%\\viogpudo\\w11\\{a}\\*.exe "%ProgramFiles%\\VioGpu\\" >> "%LOG%" 2>&1\r\n'
        '"%ProgramFiles%\\VioGpu\\vgpusrv.exe" -i >> "%LOG%" 2>&1\r\n'
        "exit /b 0\r\n"
    )


# --- post-install Defender disable .cmd (CRLF) -------------------------------
# Runs at first logon as the (admin) user, AFTER setup, so a failure here cannot
# break the install. It does NOT touch boot-start Defender drivers (doing that
# during specialize is what caused the "computer restarted unexpectedly" loop).
# On current consumer Windows 11, Tamper Protection may silently block the
# Set-MpPreference call; the policy keys are the part most likely to persist.


def disable_defender_cmd():
    return (
        "@echo off\r\n"
        "setlocal\r\n"
        "set LOG=%SystemRoot%\\Temp\\defender-off.log\r\n"
        'echo Disabling Microsoft Defender (best effort) >> "%LOG%"\r\n'
        'reg add "HKLM\\SOFTWARE\\Policies\\Microsoft\\Windows Defender" /v DisableAntiSpyware /t REG_DWORD /d 1 /f >> "%LOG%" 2>&1\r\n'
        'reg add "HKLM\\SOFTWARE\\Policies\\Microsoft\\Windows Defender\\Real-Time Protection" /v DisableRealtimeMonitoring /t REG_DWORD /d 1 /f >> "%LOG%" 2>&1\r\n'
        'reg add "HKLM\\SOFTWARE\\Policies\\Microsoft\\Windows Defender\\Real-Time Protection" /v DisableBehaviorMonitoring /t REG_DWORD /d 1 /f >> "%LOG%" 2>&1\r\n'
        "rem Try the live toggle too (blocked if Tamper Protection is on; failure is logged, not fatal)\r\n"
        'powershell -NoProfile -ExecutionPolicy Bypass -Command "try { Set-MpPreference -DisableRealtimeMonitoring $true -ErrorAction Stop } catch { Write-Output $_.Exception.Message }" >> "%LOG%" 2>&1\r\n'
        "exit /b 0\r\n"
    )


# --- post-install tweaks .cmd (CRLF), run during specialize ------------------
# Put all the tweaks in a batch file invoked by the same proven RunSynchronous
# mechanism as the virtio drivers, instead of as separate XML command elements.
# Batch content can't cause an unattend-schema parse error, and each command
# logs independently; the script always exits 0 so it can never abort Setup.


def setup_tweaks_cmd(computer_name):
    hp_guid = "8c5e7fda-e8bf-4a96-9a85-a6e23a8c635c"  # High performance power scheme
    lines = [
        "@echo off",
        "setlocal",
        "set LOG=%SystemRoot%\\Temp\\setup-tweaks.log",
        'echo Applying post-install tweaks >> "%LOG%"',
        "rem Set the computer name directly in the registry. Recent Windows 11 builds",
        "rem (24H2+) may ignore <ComputerName> in the answer file and assign a random",
        "rem name; these values take effect on the reboot that follows specialize.",
        f'reg add HKLM\\SYSTEM\\CurrentControlSet\\Control\\ComputerName\\ComputerName /v ComputerName /t REG_SZ /d {computer_name} /f >> "%LOG%" 2>&1',
        f'reg add HKLM\\SYSTEM\\CurrentControlSet\\Services\\Tcpip\\Parameters /v Hostname /t REG_SZ /d {computer_name} /f >> "%LOG%" 2>&1',
        f'reg add HKLM\\SYSTEM\\CurrentControlSet\\Services\\Tcpip\\Parameters /v "NV Hostname" /t REG_SZ /d {computer_name} /f >> "%LOG%" 2>&1',
        "rem High performance power plan",
        f'powercfg /setactive {hp_guid} >> "%LOG%" 2>&1',
        "rem Never sleep / display-off / disk-off / hibernate, on AC and battery",
        'powercfg /change standby-timeout-ac 0 >> "%LOG%" 2>&1',
        'powercfg /change standby-timeout-dc 0 >> "%LOG%" 2>&1',
        'powercfg /change monitor-timeout-ac 0 >> "%LOG%" 2>&1',
        'powercfg /change monitor-timeout-dc 0 >> "%LOG%" 2>&1',
        'powercfg /change disk-timeout-ac 0 >> "%LOG%" 2>&1',
        'powercfg /change disk-timeout-dc 0 >> "%LOG%" 2>&1',
        'powercfg /change hibernate-timeout-ac 0 >> "%LOG%" 2>&1',
        'powercfg /change hibernate-timeout-dc 0 >> "%LOG%" 2>&1',
        "rem Disable automatic Windows Updates",
        'reg add HKLM\\SOFTWARE\\Policies\\Microsoft\\Windows\\WindowsUpdate\\AU /v NoAutoUpdate /t REG_DWORD /d 1 /f >> "%LOG%" 2>&1',
        "rem Disable the Windows Search service",
        'reg add HKLM\\SYSTEM\\CurrentControlSet\\Services\\WSearch /v Start /t REG_DWORD /d 4 /f >> "%LOG%" 2>&1',
        "rem Enable Win32 long path (>260 char) support",
        'reg add HKLM\\SYSTEM\\CurrentControlSet\\Control\\FileSystem /v LongPathsEnabled /t REG_DWORD /d 1 /f >> "%LOG%" 2>&1',
        "rem Turn off the Windows firewall for all profiles",
        'netsh advfirewall set allprofiles state off >> "%LOG%" 2>&1',
        "rem --- Disable Microsoft Defender during specialize ---",
        "rem Tamper Protection is not yet active in this pass, so policy keys written",
        "rem here are far more likely to persist than the same keys written at first",
        "rem logon. These are policy/config keys only -- no boot-start driver is",
        "rem touched, which is what previously caused a boot loop.",
        'reg add "HKLM\\SOFTWARE\\Policies\\Microsoft\\Windows Defender" /v DisableAntiSpyware /t REG_DWORD /d 1 /f >> "%LOG%" 2>&1',
        'reg add "HKLM\\SOFTWARE\\Policies\\Microsoft\\Windows Defender" /v DisableAntiVirus /t REG_DWORD /d 1 /f >> "%LOG%" 2>&1',
        'reg add "HKLM\\SOFTWARE\\Policies\\Microsoft\\Windows Defender\\Real-Time Protection" /v DisableRealtimeMonitoring /t REG_DWORD /d 1 /f >> "%LOG%" 2>&1',
        'reg add "HKLM\\SOFTWARE\\Policies\\Microsoft\\Windows Defender\\Real-Time Protection" /v DisableBehaviorMonitoring /t REG_DWORD /d 1 /f >> "%LOG%" 2>&1',
        'reg add "HKLM\\SOFTWARE\\Policies\\Microsoft\\Windows Defender\\Real-Time Protection" /v DisableOnAccessProtection /t REG_DWORD /d 1 /f >> "%LOG%" 2>&1',
        'reg add "HKLM\\SOFTWARE\\Policies\\Microsoft\\Windows Defender\\Real-Time Protection" /v DisableScanOnRealtimeEnable /t REG_DWORD /d 1 /f >> "%LOG%" 2>&1',
        "rem Pre-clear the Tamper Protection flag while it is still writable",
        'reg add "HKLM\\SOFTWARE\\Microsoft\\Windows Defender\\Features" /v TamperProtection /t REG_DWORD /d 0 /f >> "%LOG%" 2>&1',
        "rem Stop Defender's scheduled scans",
        'schtasks /Change /TN "Microsoft\\Windows\\Windows Defender\\Windows Defender Scheduled Scan" /DISABLE >> "%LOG%" 2>&1',
        'schtasks /Change /TN "Microsoft\\Windows\\Windows Defender\\Windows Defender Cache Maintenance" /DISABLE >> "%LOG%" 2>&1',
        'schtasks /Change /TN "Microsoft\\Windows\\Windows Defender\\Windows Defender Cleanup" /DISABLE >> "%LOG%" 2>&1',
        'schtasks /Change /TN "Microsoft\\Windows\\Windows Defender\\Windows Defender Verification" /DISABLE >> "%LOG%" 2>&1',
        "exit /b 0",
    ]
    return "".join(line + "\r\n" for line in lines)


# --- first-logon .cmd (CRLF): make automatic logon permanent -----------------
# The unattend AutoLogon only covers LogonCount logons; this makes it persist.


def firstlogon_cmd(username, password, computer_name):
    key = "HKLM\\SOFTWARE\\Microsoft\\Windows NT\\CurrentVersion\\Winlogon"
    lines = [
        "@echo off",
        "setlocal",
        "set LOG=%SystemRoot%\\Temp\\firstlogon.log",
        "rem Some Windows 11 builds discard <ComputerName> (and the registry writes in",
        "rem setup-tweaks.cmd) and assign their own name during OOBE. Setup is finished",
        "rem by now, so rename via the supported API; it takes effect on the next reboot.",
        f'echo Current computer name: %COMPUTERNAME%, wanted: {computer_name} >> "%LOG%"',
        (
            f'if /i not "%COMPUTERNAME%"=="{computer_name}" powershell -NoProfile -ExecutionPolicy Bypass'
            f' -Command "Rename-Computer -NewName \'{computer_name}\' -Force" >> "%LOG%" 2>&1'
        ),
        f'reg add "{key}" /v AutoAdminLogon /t REG_SZ /d 1 /f >> "%LOG%" 2>&1',
        f'reg add "{key}" /v DefaultUserName /t REG_SZ /d "{username}" /f >> "%LOG%" 2>&1',
        f'reg add "{key}" /v DefaultPassword /t REG_SZ /d "{password}" /f >> "%LOG%" 2>&1',
        f'reg delete "{key}" /v AutoLogonCount /f >> "%LOG%" 2>&1',
        "exit /b 0",
    ]
    return "".join(line + "\r\n" for line in lines)


# --- Cygwin (first logon) ----------------------------------------------------
# cygwin-install.cmd runs as a FirstLogonCommand (elevated, as the admin user):
# it installs Cygwin unattended from the setup exe on the unattend ISO, then
# runs cygwin-setup.sh under Cygwin bash for the post-install configuration.
# Cygwin has no native ARM64 build; on ARM64 Windows it runs under x64 emulation.

CYGWIN_SETUP_URL = "https://cygwin.com/setup-x86_64.exe"
CYGWIN_SETUP_EXE = "setup-x86_64.exe"
CYGWIN_ROOT = "C:\\cygwin64"
CYGWIN_PACKAGES = [
    "vim",
    "dos2unix",
    "rsync",
    "openssh",
    "unzip",
    "wget",
    "make",
    "zsh",
    "patch",
    "bash-completion",
    "curl",
    "screen",
    "ncurses",  # for tic, to compile the kitty terminfo
]


def cygwin_install_cmd(mirror):
    root = CYGWIN_ROOT
    lines = [
        "@echo off",
        "setlocal",
        "set LOG=%SystemRoot%\\Temp\\cygwin-install.log",
        "set SRC=%~dp0",
        'echo Installing Cygwin from %SRC% >> "%LOG%"',
        (
            f'"%SRC%{CYGWIN_SETUP_EXE}" --quiet-mode --wait --root {root} --site {mirror}'
            f" --local-package-dir {root}\\var\\cache\\setup"
            f' --packages {",".join(CYGWIN_PACKAGES)} >> "%LOG%" 2>&1'
        ),
        f"if not exist {root}\\bin\\bash.exe (",
        '    echo Cygwin install failed: bash.exe missing >> "%LOG%"',
        "    exit /b 0",
        ")",
        "rem Cygwin accepts forward-slash DOS paths; stdin from NUL so a stray prompt cannot hang logon",
        "set SCRIPT=%SRC:\\=/%cygwin-setup.sh",
        f'{root}\\bin\\bash.exe --login "%SCRIPT%" < NUL >> "%LOG%" 2>&1',
        'echo cygwin-setup.sh exited with %ERRORLEVEL% >> "%LOG%"',
        "exit /b 0",
    ]
    return "".join(line + "\r\n" for line in lines)


def cygwin_setup_sh(username, password):
    u, p = shlex.quote(username), shlex.quote(password)
    return f"""#!/bin/bash
# Post-install Cygwin configuration; run by cygwin-install.cmd (output goes to its log).
USERNAME={u}
PASSWORD={p}
SCRIPT_DIR=$(cd "$(dirname "$0")" && pwd)   # the unattend ISO root, holds authorized_keys
log() {{ echo "[cygwin-setup] $*"; }}

# editrights and ssh-host-config need an elevated admin token. In Cygwin, the
# Administrators group (gid 544) only appears in `id -G` when elevated.
if ! id -G | tr ' ' '\\n' | grep -qx 544; then
    log "ERROR: not running elevated (no Administrators group in token); aborting"
    exit 1
fi

log "Setting db_shell to /bin/zsh in /etc/nsswitch.conf"
if grep -q '^db_shell:' /etc/nsswitch.conf; then
    sed -i 's|^db_shell:.*|db_shell: /bin/zsh|' /etc/nsswitch.conf
else
    echo 'db_shell: /bin/zsh' >> /etc/nsswitch.conf
fi

for right in SeAssignPrimaryTokenPrivilege SeCreateTokenPrivilege SeTcbPrivilege \\
             SeServiceLogonRight SeCreateSymbolicLinkPrivilege; do
    log "editrights -a $right -u $USERNAME"
    editrights -a "$right" -u "$USERNAME" || log "WARNING: editrights $right failed"
done

log "Running ssh-host-config"
ssh-host-config --yes --user "$USERNAME" --pwd "$PASSWORD" --port 22 \\
    || log "WARNING: ssh-host-config exited with $?"

# --yes answers yes to the StrictModes question too; turn it off afterwards.
log "Setting StrictModes no in /etc/sshd_config"
if grep -Eq '^[#[:space:]]*StrictModes' /etc/sshd_config; then
    sed -i -E 's/^[#[:space:]]*StrictModes.*/StrictModes no/' /etc/sshd_config
else
    echo 'StrictModes no' >> /etc/sshd_config
fi

# Ensure the user's Cygwin home exists (ssh-host-config / mkpasswd may not have
# created it yet), then drop in an empty .zshrc so the first zsh login skips the
# new-user setup menu, and install authorized_keys for passwordless ssh.
HOME_DIR="/home/$USERNAME"
log "Preparing $HOME_DIR"
mkdir -p "$HOME_DIR"

# Install host dotfiles if they were copied onto the media (names mapped from
# ".foo" to "dotfile-foo" to keep the ISO builder happy); dos2unix in case the
# host saved them with CRLF. Always leave a .zshrc so the first zsh login skips
# the new-user setup menu.
for name in zshrc vimrc; do
    src="$SCRIPT_DIR/dotfile-$name"
    if [ -f "$src" ]; then
        log "Installing .$name from host"
        cp "$src" "$HOME_DIR/.$name"
        dos2unix "$HOME_DIR/.$name" >/dev/null 2>&1
    fi
done
if [ ! -f "$HOME_DIR/.zshrc" ]; then
    log "Creating empty $HOME_DIR/.zshrc"
    touch "$HOME_DIR/.zshrc"
fi

# Compile the host's kitty terminfo (if copied onto the media) so that
# programs such as screen work when ssh-ing in from kitty with TERM=xterm-kitty.
if [ -f "$SCRIPT_DIR/kitty.terminfo" ]; then
    log "Installing kitty terminfo"
    tic -x -o "$HOME_DIR/.terminfo" "$SCRIPT_DIR/kitty.terminfo" || log "WARNING: tic of kitty terminfo failed"
fi

# Set an sshd_config directive to a value, replacing any existing (even commented) line.
set_sshd() {{
    local key=$1 val=$2
    if grep -Eqi "^[#[:space:]]*$key\\b" /etc/sshd_config; then
        sed -i -E "s|^[#[:space:]]*$key\\b.*|$key $val|I" /etc/sshd_config
    else
        echo "$key $val" >> /etc/sshd_config
    fi
}}

if [ -f "$SCRIPT_DIR/authorized_keys" ]; then
    log "Installing authorized_keys"
    mkdir -p "$HOME_DIR/.ssh"
    cp "$SCRIPT_DIR/authorized_keys" "$HOME_DIR/.ssh/authorized_keys"
    chmod 700 "$HOME_DIR/.ssh"
    chmod 600 "$HOME_DIR/.ssh/authorized_keys"
    # Keys are installed, so lock sshd down to key-only authentication.
    log "Restricting sshd to public-key authentication"
    set_sshd PasswordAuthentication no
    set_sshd KbdInteractiveAuthentication no
    set_sshd UsePAM no
else
    log "WARNING: authorized_keys not found on unattend media; keeping password ssh enabled"
fi

# Give the user sole ownership of the home tree so sshd accepts the key.
chown -R "$USERNAME" "$HOME_DIR" || log "WARNING: chown of $HOME_DIR failed"

log "Starting cygsshd"
net start cygsshd || log "WARNING: net start cygsshd failed"
log "Done"
exit 0
"""


# --- swtpm -------------------------------------------------------------------


def start_swtpm(tpm_dir):
    """Start swtpm if available; return QEMU args for the TPM (empty if none)."""
    if not shutil.which("swtpm"):
        print("WARNING: swtpm not installed; starting without a TPM.", file=sys.stderr)
        return []
    os.makedirs(tpm_dir, exist_ok=True)
    sock = os.path.join(tpm_dir, "swtpm-sock")
    # Stop any leftover swtpm for this VM.
    subprocess.run(["pkill", "-f", f"swtpm socket.*{sock}"], stderr=subprocess.DEVNULL, stdout=subprocess.DEVNULL, check=False)
    subprocess.check_call(
        [
            "swtpm",
            "socket",
            "--tpm2",
            "--tpmstate",
            f"dir={tpm_dir}",
            "--ctrl",
            f"type=unixio,path={sock}",
            "--terminate",
            "--daemon",
        ]
    )
    # arm 'virt': MMIO TPM; ppi=off because the PPI region isn't 16K-aligned (HVF rejects it).
    # x86 q35: ISA TPM-TIS.
    tpm_device = "tpm-tis-device,tpmdev=tpm0,ppi=off" if ARCH == "arm64" else "tpm-tis,tpmdev=tpm0"
    return [
        "-chardev",
        f"socket,id=chrtpm,path={sock}",
        "-tpmdev",
        "emulator,id=tpm0,chardev=chrtpm",
        "-device",
        tpm_device,
    ]


# --- bypy machine spec -------------------------------------------------------
# Emit a QEMU machine spec (one arg per line, '#' comments) in the format used
# by kovidgoyal/bypy for its Windows VM. bypy launches qemu-system-* with these
# args and manages swtpm itself at the referenced socket path.


def copy_firmware_code(firmware_code):
    """Copy the read-only UEFI code firmware into the project dir; return its
    relative name. Keeping it local lets the machine spec use relative paths."""
    local = os.path.basename(firmware_code)
    if os.path.abspath(firmware_code) != os.path.abspath(local):
        shutil.copyfile(firmware_code, local)
    return local


def machine_spec(firmware_code, disk, ram, cpus):
    """Return a bypy-format machine spec for the installed VM on this host.

    firmware_code must be a path relative to the project dir (see copy_firmware_code).
    """
    if ARCH == "arm64":
        cpu = "host"
        machine = "type=virt,highmem=on,accel=hvf"
        tpm_dev = "tpm-tis-device,tpmdev=tpm0,ppi=off"
    else:  # amd64
        cpu = "host,hv_relaxed,hv_spinlocks=0x1fff,hv_vapic,hv_time,+aes,+vmx"
        machine = "type=q35,accel=kvm"
        tpm_dev = "tpm-tis,tpmdev=tpm0"
    lines = [
        f"# QEMU machine spec for bypy (Windows 11 {ARCH}; generated by install.py)",
        f"-cpu {cpu}",
        f"-m {ram}",
        f"-smp {cpus},sockets=1,cores={cpus},threads=1",
        f"-machine {machine}",
        "# TPM (bypy starts swtpm at this socket path)",
        "-chardev socket,id=chrtpm,path=tpm/swtpm.sock",
        "-tpmdev emulator,id=tpm0,chardev=chrtpm",
        f"-device {tpm_dev}",
        "# Disk: NVMe to match how install.py installed Windows. The guest has no",
        "# virtio-blk (viostor) driver, so 'if=virtio' here would not boot.",
        f"-drive if=none,id=system,format=qcow2,file={disk}",
        "-device nvme,drive=system,serial=win11disk",
        "-rtc base=localtime,clock=host",
        "# USB input devices",
        "-device qemu-xhci -device usb-tablet -device usb-kbd",
        "# Network: ssh reachable on the auto-assigned forwarded host port",
        "-netdev user,id=net0,hostfwd=tcp:0.0.0.0:0-:22",
        "-device virtio-net-pci,netdev=net0",
        "# EFI firmware (non-secureboot, matching the install) + writable vars store",
        f"-drive if=pflash,format=raw,readonly=on,file={firmware_code}",
        "-drive if=pflash,format=raw,file=efi-vars.fd",
    ]
    return "\n".join(lines) + "\n"


# --- main --------------------------------------------------------------------


def main():
    here = Path(__file__).resolve().parent
    os.chdir(here)

    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--iso", help="Windows install ISO (default: newest match in --iso-dir)")
    ap.add_argument("--iso-dir", default="/tmp", help="directory to search for the ISO (default: /tmp)")
    ap.add_argument("--disk", default="SystemDisk.qcow2", help="VM system disk image")
    ap.add_argument("--disk-gb", type=int, default=256, help="system disk size in GB")
    ap.add_argument("--ram", default="6G", help="guest RAM (QEMU -m syntax)")
    ap.add_argument("--cpus", type=int, default=4, help="guest vCPUs")
    ap.add_argument("--username", default="kovid", help="local admin account name")
    ap.add_argument("--password", default="et tu brutus", help="local admin password")
    ap.add_argument("--display", default=DISPLAY_DEFAULT, help="QEMU -display backend")
    ap.add_argument("--image-index", type=int, default=3, help="WIM image index to install (3 = Pro)")
    ap.add_argument("--cygwin-mirror", default="https://mirrors.kernel.org/sourceware/cygwin/", help="Cygwin package mirror used during the in-guest install")
    ap.add_argument("--dry-run", action="store_true", help="generate files and print the QEMU command, but do not launch")
    ap.add_argument("--machine-spec", action="store_true", help="print a kovidgoyal/bypy machine spec for the installed VM and exit")
    args = ap.parse_args()

    if args.machine_spec:
        firmware_code, _ = find_firmware()
        local_fw = copy_firmware_code(firmware_code)
        spec = machine_spec(local_fw, args.disk, args.ram, args.cpus)
        Path("machine-spec").write_text(spec)
        sys.stdout.write(spec)
        return

    iso = find_install_iso(args.iso, args.iso_dir)
    firmware_code, vars_template = find_firmware()
    if not args.dry_run:
        firmware_code = copy_firmware_code(firmware_code)  # local relative copy

    virtio_iso = os.environ.get("VIRTIO_ISO", "virtio/virtio-win.iso")
    virtio_url = "https://fedorapeople.org/groups/virt/virtio-win/direct-downloads/stable-virtio/virtio-win.iso"
    if not os.path.isfile(virtio_iso) and not args.dry_run:
        print("Downloading virtio-win drivers ISO...")
        os.makedirs(os.path.dirname(virtio_iso) or ".", exist_ok=True)
        part = virtio_iso + ".part"
        download(virtio_url, part)
        os.replace(part, virtio_iso)

    # Cygwin installer (cached; copied onto the unattend ISO).
    cygwin_setup = os.path.join("cygwin", CYGWIN_SETUP_EXE)
    if not os.path.isfile(cygwin_setup) and not args.dry_run:
        print("Downloading Cygwin installer...")
        os.makedirs("cygwin", exist_ok=True)
        part = cygwin_setup + ".part"
        download(CYGWIN_SETUP_URL, part)
        os.replace(part, cygwin_setup)

    # System disk (first run only).
    if not os.path.isfile(args.disk) and not args.dry_run:
        subprocess.check_call(["qemu-img", "create", "-f", "qcow2", args.disk, f"{args.disk_gb}G"])

    # Writable UEFI variable store (must match firmware size).
    vars_fd = "efi-vars.fd"
    if not os.path.isfile(vars_fd) and not args.dry_run:
        shutil.copyfile(vars_template, vars_fd)

    # Partition layout: EFI 100MB, MSR 16MB, Windows, Recovery ~1GB at end.
    efi_mb, msr_mb, recovery_mb = 100, 16, 1024
    windows_mb = args.disk_gb * 1024 - efi_mb - msr_mb - recovery_mb - 16  # 16MB slack

    cfg = {
        "username": args.username,
        "password": args.password,
        "computer_name": "win-arm64" if ARCH == "arm64" else "win-amd64",
        "ui_lang": "en-US",
        "user_locale": "en-IN",
        "input_locale": "0409:00000409",
        "time_zone": "India Standard Time",
        "product_key": "VK7JG-NPHTM-C97JM-9MPGT-3V66T",  # generic Pro key (does NOT activate)
        "image_index": args.image_index,
        "efi_mb": efi_mb,
        "msr_mb": msr_mb,
        "windows_mb": windows_mb,
    }

    # Write answer file + helper scripts, then build the unattend ISO.
    unattend_dir = "unattend"
    os.makedirs(unattend_dir, exist_ok=True)
    Path(unattend_dir, "autounattend.xml").write_text(autounattend_xml(cfg), encoding="utf-8")
    Path(unattend_dir, "install-virtio.cmd").write_bytes(install_virtio_cmd().encode("ascii"))
    Path(unattend_dir, "disable-defender.cmd").write_bytes(disable_defender_cmd().encode("ascii"))
    Path(unattend_dir, "setup-tweaks.cmd").write_bytes(setup_tweaks_cmd(cfg["computer_name"]).encode("ascii"))
    Path(unattend_dir, "firstlogon.cmd").write_bytes(firstlogon_cmd(args.username, args.password, cfg["computer_name"]).encode("ascii", "replace"))
    Path(unattend_dir, "cygwin-install.cmd").write_bytes(cygwin_install_cmd(args.cygwin_mirror).encode("ascii"))
    Path(unattend_dir, "cygwin-setup.sh").write_bytes(cygwin_setup_sh(args.username, args.password).encode("utf-8"))
    if os.path.isfile(cygwin_setup):
        shutil.copyfile(cygwin_setup, os.path.join(unattend_dir, CYGWIN_SETUP_EXE))
    # Host public keys -> guest ~/.ssh/authorized_keys for passwordless ssh.
    host_authkeys = os.path.expanduser("~/.ssh/authorized_keys")
    if os.path.isfile(host_authkeys):
        shutil.copyfile(host_authkeys, os.path.join(unattend_dir, "authorized_keys"))
    else:
        print(f"NOTE: {host_authkeys} not found; guest ssh will require a password.")
    # Host dotfiles -> guest home (copied onto the media under a dotfiles/ dir so
    # their leading dot does not confuse the ISO builder; names are mapped below).
    for src_name in (".zshrc", ".vimrc"):
        host_file = os.path.expanduser(f"~/{src_name}")
        if os.path.isfile(host_file):
            # ".zshrc" -> "dotfile-zshrc" on the media.
            dest = os.path.join(unattend_dir, "dotfile-" + src_name.lstrip("."))
            shutil.copyfile(host_file, dest)
    # Host kitty terminfo -> guest ~/.terminfo (compiled with tic in the guest).
    try:
        ti = subprocess.run(["infocmp", "-a", "xterm-kitty"], capture_output=True, check=True).stdout
    except (OSError, subprocess.CalledProcessError):
        print("NOTE: could not get xterm-kitty terminfo via infocmp; screen will not work over ssh from kitty.")
    else:
        Path(unattend_dir, "kitty.terminfo").write_bytes(ti)
    unattend_iso = "unattend.iso"
    build_iso(unattend_dir, unattend_iso)

    tpm_args = [] if args.dry_run else start_swtpm(os.path.join(os.getcwd(), "tpm"))

    # --- QEMU invocation (architecture-specific) ---
    if ARCH == "arm64":
        machine_args = ["-machine", "virt,highmem=on"]
        display_dev = ["-device", "ramfb"]
    else:  # amd64
        machine_args = ["-machine", "q35"]
        display_dev = ["-vga", "std"]

    qemu = [
        QEMU_BIN,
        "-name",
        f"Windows 11 {'ARM' if ARCH == 'arm64' else 'x64'}",
        *machine_args,
        "-accel",
        ACCEL,
        "-cpu",
        "host",
        "-smp",
        str(args.cpus),
        "-m",
        args.ram,
        "-drive",
        f"if=pflash,format=raw,readonly=on,file={firmware_code}",
        "-drive",
        f"if=pflash,format=raw,file={vars_fd}",
        *display_dev,
        "-device",
        "qemu-xhci",
        "-device",
        "usb-kbd",
        "-device",
        "usb-tablet",
        "-drive",
        f"if=none,id=installer,media=cdrom,readonly=on,file={iso}",
        "-device",
        "usb-storage,drive=installer,bootindex=0",
        "-drive",
        f"if=none,id=unattend,media=cdrom,readonly=on,file={unattend_iso}",
        "-device",
        "usb-storage,drive=unattend",
        "-drive",
        f"if=none,id=virtio,media=cdrom,readonly=on,file={virtio_iso}",
        "-device",
        "usb-storage,drive=virtio",
        "-device",
        "virtio-balloon-pci",
        "-device",
        "virtio-rng-pci",
        "-device",
        "virtio-serial-pci",
        "-device",
        "pvpanic-pci",
        "-drive",
        f"if=none,id=system,format=qcow2,file={args.disk}",
        "-device",
        "nvme,drive=system,serial=win11disk,bootindex=1",
        "-nic",
        "user,model=virtio-net-pci",
        *tpm_args,
        "-display",
        args.display,
        "-serial",
        "none",
    ]

    print(f"\nHost: {SYSTEM}/{MACHINE} -> installing Windows 11 {ARCH}")
    print(f"Install ISO: {iso}")
    print("Press a key in the QEMU window when prompted to boot from the CD.")
    print("WARNING: booting the installer again later will WIPE the VM disk automatically.")
    print('After installation, just let the "Press any key" prompt time out.\n')

    if args.dry_run:
        print("DRY RUN - would exec:\n  " + " ".join(qemu))
        return

    os.execvp(qemu[0], qemu)


if __name__ == "__main__":
    main()
