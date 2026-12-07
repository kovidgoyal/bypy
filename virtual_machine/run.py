#!/usr/bin/env python
# vim:fileencoding=utf-8
# License: GPLv3 Copyright: 2020, Kovid Goyal <kovid at kovidgoyal.net>

import atexit
import json
import os
import platform
import shlex
import shutil
import socket
import subprocess
import sys
import threading
from functools import wraps
from time import monotonic, sleep
from urllib.parse import urlparse

is_running_remotely = False
monitor_template = '{}/monitor.socket'
machine_spec_template = '{}/machine-spec'
BUILD_VM_USER = 'kovid'
disable_known_hosts = ['-o', 'UserKnownHostsFile=/dev/null', '-o', 'StrictHostKeyChecking=no', '-o', 'LogLevel=ERROR']

try:
    import pwd
except ModuleNotFoundError:
    USER = os.environ.get('USER', 'kovid')
else:
    USER = pwd.getpwuid(os.geteuid()).pw_name


def os_from_machine_spec(raw):
    if 'isa-applesmc' in raw:
        return 'macos'
    if '-rtc base=localtime,clock=host' in raw:
        return 'windows'
    return 'linux'


def metadata_from_vm_dir(vm_dir):
    with open(machine_spec_template.format(vm_dir)) as f:
        raw = f.read()
    is_accelerated = bool(resolve_machine_spec(raw.splitlines())[1])
    return {'os': os_from_machine_spec(raw), 'is_accelerated': is_accelerated}


def shutdown_cmd_for_os(os):
    if os == 'linux':
        return ['sudo', 'poweroff']
    if os == 'windows':
        return 'shutdown.exe -s -f -t 0'.split()
    return ['osascript', '-e', """'tell app "System Events" to shut down'"""]


with_gui = False


def host_arch():
    m = platform.machine().lower()
    return {'arm64': 'aarch64', 'amd64': 'x86_64', 'x64': 'x86_64'}.get(m, m)


def guest_arch_for_machine(machine):
    if 'q35' in machine:
        return 'x86_64'
    if 'virt' in machine:
        return 'aarch64'
    raise ValueError(f'Unknown machine type: {machine}')


def available_accelerator(guest_arch):
    ''' Return the hardware accelerator usable on this host for the specified
    guest architecture or the empty string if the guest must be emulated. '''
    if guest_arch != host_arch():
        return ''
    if sys.platform == 'darwin':
        return 'hvf'
    if sys.platform.startswith('linux') and os.access('/dev/kvm', os.R_OK | os.W_OK):
        return 'kvm'
    return ''


def explicit_accelerator(args, machine):
    ''' Return the accelerator explicitly requested by the machine spec, via
    -machine accel=, -enable-kvm or -accel, or the empty string if none. '''
    for x in machine.split(','):
        k, sep, v = x.partition('=')
        if sep and k == 'accel':
            return v
    if '-enable-kvm' in args:
        return 'kvm'
    for i, x in enumerate(args[:-1]):
        if x == '-accel':
            for y in args[i+1].split(','):
                k, sep, v = y.partition('=')
                if not sep:
                    return k
                if k == 'accel':
                    return v
    return ''


def resolve_machine_spec(lines):
    ''' Convert the lines of a machine-spec into QEMU arguments, adapting them
    to the host this is running on. If the spec does not explicitly choose an
    accelerator (via -machine accel=, -enable-kvm or -accel) then the best
    accelerator for this host is used, and a -cpu max is replaced by -cpu host
    when accelerated. Returns the arguments, the accelerator in use (empty
    string for emulation) and the guest architecture. '''
    ans = []
    for line in lines:
        line = line.strip()
        if line and not line.startswith('#'):
            ans.extend(shlex.split(line))
    try:
        midx = ans.index('-machine') + 1
        machine = ans[midx]
    except (ValueError, IndexError):
        raise ValueError('No -machine specification found')
    guest_arch = guest_arch_for_machine(machine)
    explicit_accel = explicit_accelerator(ans, machine)
    if explicit_accel:
        return ans, ('' if explicit_accel == 'tcg' else explicit_accel), guest_arch
    accel = available_accelerator(guest_arch)
    if accel:
        ans[midx] = f'{machine},accel={accel}'
    for i, x in enumerate(ans[:-1]):
        if x == '-cpu':
            cpu = ans[i+1]
            if accel:
                if cpu.split(',')[0] == 'max':
                    ans[i+1] = 'host'
            elif guest_arch == 'aarch64' and cpu == 'max':
                # Use a faster to emulate implementation of pointer authentication
                ans[i+1] = 'max,pauth-impdef=on'
    return ans, accel, guest_arch


def cmdline_for_machine_spec(lines, monitor_path):
    ans, accel, guest_arch = resolve_machine_spec(lines)
    prefix = [find_executable(f'qemu-system-{guest_arch}')]
    # -accel cannot be combined with -enable-kvm as that sets -machine accel=
    if accel == 'kvm' and '-enable-kvm' not in ans and '-accel' not in ans:
        prefix.append('-enable-kvm')
    ans.extend(['-k', 'en-us'])
    ans.extend(['-monitor', f'unix:{monitor_path},server,nowait'])
    if with_gui:
        ans.extend(('-display', 'gtk,zoom-to-fit=on'))
    else:
        ans.append('-nographic')
    return prefix + ans


def connect_to_monitor(monitor_path, timeout=2):
    # QEMU's monitor accepts only one client at a time and stops listening
    # briefly after a client disconnects, so retry refused connections
    start = monotonic()
    while True:
        s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        try:
            s.connect(monitor_path)
        except ConnectionRefusedError:
            s.close()
            if monotonic() - start > timeout:
                raise
            sleep(0.05)
        else:
            return s


def run_monitor_command(monitor_path, cmd='info usernet', data_is_complete=lambda x: False, get_output=True, timeout=0.5):
    s = connect_to_monitor(monitor_path)
    with s:
        s.sendall(cmd.encode('utf-8') + b'\n')
        if not get_output:
            return ''
        data = b''
        begin = monotonic()
        s.setblocking(False)
        while True:
            if data and monotonic() - begin > timeout:
                break
            try:
                q = s.recv(4096)
            except BlockingIOError:
                sleep(0.001)
                continue
            if q:
                data += q
                q = data.decode('utf-8', 'replace')
                if data_is_complete(q):
                    return q
                begin = monotonic()
            else:
                sleep(0.01)
        return data.decode('utf-8', 'replace')


def monitor_is_live(monitor_path):
    ''' Return True if a VM is listening on monitor_path. A socket file that
    nothing is listening on, left behind when QEMU dies, is deleted. '''
    if not os.path.exists(monitor_path):
        return False
    try:
        connect_to_monitor(monitor_path).close()
    except ConnectionRefusedError:
        print('Removing stale monitor socket', monitor_path, file=sys.stderr)
        try:
            os.remove(monitor_path)
        except FileNotFoundError:
            pass
        return False
    return True


def get_ssh_port(monitor_path):

    def data_is_complete(raw):
        for line in raw.splitlines():
            parts = line.strip().split()
            if parts and parts[0] == 'TCP[HOST_FORWARD]' and len(parts) > 3:
                return parts[3]
        return False
    data = run_monitor_command(monitor_path, 'info usernet', data_is_complete)
    return int(data_is_complete(data))


def find_executable(name):
    # On macOS hosts Homebrew installs to locations that are often not on PATH
    # (for example when run via sudo or ssh)
    if ans := shutil.which(name):
        return ans
    for prefix in ('/opt/homebrew/bin', '/usr/local/bin'):
        q = os.path.join(prefix, name)
        if os.access(q, os.X_OK):
            return q
    raise SystemExit(f'Could not find the {name} executable, make sure it is installed')


def startup(vm_dir, timeout=30):
    start = monotonic()
    monitor_path = monitor_template.format(vm_dir)
    with open(machine_spec_template.format(vm_dir)) as f:
        cmdline = cmdline_for_machine_spec(f, monitor_path)
    swtpm = None
    if (tpm_dir := os.path.join(vm_dir, 'tpm')) and os.path.isdir(tpm_dir):
        tpm_state = f'dir={tpm_dir}'
        # Kill any swtpm left over from a previous failed start of this VM,
        # it would otherwise hold the lock on the TPM state
        subprocess.run(['pkill', '-f', f'swtpm socket --tpmstate {tpm_state} '], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        swtpm = subprocess.Popen([
            find_executable('swtpm'), 'socket', '--tpmstate', tpm_state,
            '--ctrl', f'type=unixio,path={tpm_dir}/swtpm.sock,terminate', '--tpm2'])

    def fail(msg):
        if swtpm is not None and swtpm.poll() is None:
            swtpm.kill()
        raise SystemExit(msg)

    session_name = vm_dir.strip('/').replace('/', '-').replace(' ', '_')
    cmdline = ['screen', '-U', '-d', '-m', '-S', session_name] + cmdline
    # print(shlex.join(cmdline), file=sys.stderr)
    p = subprocess.Popen(cmdline, cwd=vm_dir)
    user = USER
    if with_gui:
        print('VM started')
    else:
        print(f'VM started, attach to its console with: sudo -u {user} screen -r {session_name}', file=sys.stderr)
    print('Waiting for monitor socket creation', monitor_path, '...', file=sys.stderr)
    rc = p.wait()
    if rc != 0:
        fail(rc)
    while not os.path.exists(monitor_path):
        sleep(0.01)
        if monotonic() - start > timeout:
            fail(f'VM failed to create monitor socket in {timeout} seconds, run it manually with:\n{shlex.join(cmdline[6:])}')
    return monitor_path


def ssh_port_for_vm_dir(vm_dir, start_if_not_running=True):
    monitor_path = monitor_template.format(vm_dir)
    just_started = False
    if not monitor_is_live(monitor_path):
        if not start_if_not_running:
            return -1
        startup(vm_dir)
        just_started = True
    ans = get_ssh_port(monitor_path)
    if just_started:
        print('Waiting for SSH server to come up...', file=sys.stderr)
        start = monotonic()
        timeout = 10 # minutes
        while True:
            try:
                cp = subprocess.run(ssh_command_to(port=ans, use_master=False) + ['date'], capture_output=True, timeout=10)
            except subprocess.TimeoutExpired:
                pass
            else:
                if cp.returncode == 0:
                    break
                if cp.stderr and b'Connection reset by peer' in cp.stderr:
                    sleep(1)
            if monotonic() - start > (timeout * 60):
                raise TimeoutError(f'SSH server failed to come up in {timeout} seconds')
        print('SSH server came up in', int(monotonic() - start), 'seconds', file=sys.stderr)
    return ans


def end_ssh_master(address, socket, process):
    server, port = address
    subprocess.run(['ssh', '-O', 'exit', '-S', socket, '-p', port, server], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    if process.poll() is None:
        process.terminate()
    if process.poll() is None:
        sleep(0.1)
        process.kill()


def ssh_master_socket_path(server='localhost', port=22) -> str:
    socket = os.path.expanduser(
        f'~/.ssh/controlmasters/bypy-{server}-{port}-{os.getpid()}')
    os.makedirs(os.path.dirname(socket), exist_ok=True)
    return socket



def forwarded_port(port_to_forward: int, user=BUILD_VM_USER, server='localhost', port=22) -> str:
    server = f'{user}@{server}'
    port = str(port)
    socket = ssh_master_socket_path(server, port)
    rp = subprocess.check_output(['ssh', '-S', socket, '-O', 'forward', '-R', f'0:localhost:{port_to_forward}', server]).decode().strip()
    return rp


master_processes: dict[str, subprocess.Popen] = {}


def ssh_master_is_alive(user=BUILD_VM_USER, server='localhost', port=22) -> bool:
    server = f'{user}@{server}'
    socket = ssh_master_socket_path(server, port)
    return subprocess.run(
        ['ssh', '-S', socket, '-O', 'check', '-p', str(port), server], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL).returncode == 0


def ssh_command_to(*args, user=BUILD_VM_USER, server='localhost', port=22, allocate_tty=False, timeout=30, use_master=True):
    server = f'{user}@{server}'
    socket = ssh_master_socket_path(server, port)
    port = str(port)
    address = server, port
    ssh = ['ssh', '-p', port, '-o', f'ConnectTimeout={timeout}'] + disable_known_hosts
    if use_master:
        ssh += ['-S', socket]
        mp = master_processes.get(socket)
        if mp is not None and mp.poll() is not None:
            # master process died, for instance because the SSH server was
            # not yet up when it was started, so start a new one
            mp = None
            try:
                os.remove(socket)
            except FileNotFoundError:
                pass
        if mp is None and not os.path.exists(socket):
            master_processes[socket] = mp = subprocess.Popen(
                ssh + ['-o', 'ServerAliveInterval=5', '-o', 'ServerAliveCountMax=3', '-M', '-N', server])
            atexit.register(end_ssh_master, address, socket, mp)

    if allocate_tty:
        ssh.append('-t')
    return ssh + [server] + list(args)


actions = {}


def is_local(parsed_spec):
    server = parsed_spec.hostname or 'localhost'
    return server in ('localhost', '127.0.0.1', '::1')


def parse_ssh_spec(spec, port=22):
    p = urlparse(spec)
    if p.scheme not in ('', 'ssh'):
        raise ValueError(f'Not a valid SSH URL: {spec}')
    path = p.path
    if not path:
        # not a VM
        return '', ssh_command_to(port=p.port or port, server=p.hostname, user=p.username or USER)
    if is_local(p):
        return path, []
    server = p.hostname or 'localhost'
    if p.username:
        user = p.username
    else:
        user = USER
    port = p.port or port
    return path, ssh_command_to(port=port, server=server, user=user)


def remote_or_local(name, stdout_converter=None):

    def wrapper(func):
        @wraps(func)
        def f(spec):
            path, cmd = parse_ssh_spec(spec)
            if not cmd:
                return func(path)
            if not path:
                return func({'spec': spec, 'cmd': cmd})
            rcmd = ['python3', '-', '--running-remotely', f'{name}', path]
            with open(__file__) as f:
                script = f.read()
            start = monotonic()
            limit = 120
            # Must be longer than the time startup() waits for the VM monitor
            # socket, otherwise its error message is lost and the VM is
            # started repeatedly.
            attempt_timeout = 45
            while monotonic() - start < limit:
                try:
                    cp = subprocess.run(cmd + rcmd, input=script, text=True, timeout=attempt_timeout, stdout=subprocess.PIPE)
                except subprocess.TimeoutExpired:
                    continue
                if cp.returncode != 0:
                    raise SystemExit(cp.returncode)
                if stdout_converter is None:
                    return None
                return stdout_converter(cp.stdout.strip())
            raise SystemExit(f'Failed to run {name} on {path} remotely after {limit} seconds')
        actions[name] = f
        return f
    return wrapper


@remote_or_local('ssh_port', int)
def ssh_port(spec):
    if isinstance(spec, str):
        return ssh_port_for_vm_dir(spec)
    return urlparse(spec['spec']).port or 22


@remote_or_local('shutdown_data', str)
def shutdown_data(spec):
    m = metadata_from_vm_dir(spec)
    system = m['os']
    cmd = shutdown_cmd_for_os(system)
    return json.dumps({'metadata': m, 'cmd': cmd, 'port': ssh_port_for_vm_dir(spec, start_if_not_running=False)})


def server_from_spec(spec):
    p = urlparse(spec)
    return p.hostname or 'localhost'


def wait_for_ssh(spec, timeout=180):
    port = ssh_port(spec)
    server = server_from_spec(spec)
    start = monotonic()
    print(f'Waiting for master connection to SSH server at {server}:{port}...', file=sys.stderr)
    while monotonic() - start < timeout:
        # Re-create the command each time so that the master connection is
        # restarted if it died. Note that a successful command does not imply
        # the master is up, as ssh falls back to a direct connection when the
        # control socket does not exist, so check the master explicitly.
        cmd = ssh_command_to('date', server=server, port=port, timeout=timeout)
        try:
            cp = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
            if cp.returncode == 0 and ssh_master_is_alive(server=server, port=port):
                time = monotonic() - start
                print(f'Connected in {time:.1f} seconds', file=sys.stderr)
                return int(port)
            sleep(0.5)
        except KeyboardInterrupt:
            raise SystemExit('Interrupted by user')
    print(cp.stdout.decode('utf-8', 'replace'), file=sys.stderr)
    raise SystemExit(cp.returncode)


def start_shell(spec, port):
    cmd = ssh_command_to(server=server_from_spec(spec), port=port)
    return subprocess.run(cmd).returncode


def shell(spec, timeout=60):
    port = wait_for_ssh(spec, timeout=timeout)
    raise SystemExit(start_shell(spec, port))


def shutdown_vm_dir(vm_dir):
    timeout = 20
    start = monotonic()
    monitor_path = monitor_template.format(vm_dir)
    if not monitor_is_live(monitor_path):
        print('VM already shutdown', file=sys.stderr)
        return
    m = metadata_from_vm_dir(vm_dir)
    system = m['os']
    print('Shutting down', system, file=sys.stderr)
    run_monitor_command(monitor_path, 'system_powerdown')
    if not m['is_accelerated']:
        timeout *= 2
    while os.path.exists(monitor_path) and monotonic() - start < timeout:
        sleep(0.1)
    if os.path.exists(monitor_path):
        if start >= 0:
            print(vm_dir, 'failed to shutdown in', timeout, 'seconds. Halting', file=sys.stderr)
        run_monitor_command(monitor_path, 'quit')


@remote_or_local('ensure_halted')
def ensure_halted(vm_dir):
    timeout = 20
    start = monotonic()
    monitor_path = monitor_template.format(vm_dir)
    while os.path.exists(monitor_path) and monotonic() - start < timeout:
        sleep(0.1)
    if monitor_is_live(monitor_path):
        if start >= 0:
            print(vm_dir, 'failed to shutdown in', timeout, 'seconds. Halting', file=sys.stderr)
        run_monitor_command(monitor_path, 'quit')


def shutdown(spec):
    from urllib.parse import urlparse
    p = urlparse(spec)
    if is_local(p):
        shutdown_vm_dir(spec)
        return
    if p.scheme == 'chroot':
        print(f'{spec} is not a VM so not shutting down', file=sys.stderr)
        return
    if not p.path:
        print('Not a VM so not shutting down', file=sys.stderr)
        return
    data = json.loads(shutdown_data(spec))
    if data['port'] > 0:
        cmd = ssh_command_to(server=p.hostname, port=data['port'])
        cmd += data['cmd']
        print(shlex.join(cmd))
        for i in range(5):
            if subprocess.run(cmd).returncode == 0:
                break
        ensure_halted(spec)
    else:
        print('Server not running')


@remote_or_local('shutdown_all')
def shutdown_all(spec):
    running = []
    for x in os.listdir(spec):
        x = os.path.join(spec, x)
        if monitor_is_live(monitor_template.format(x)):
            running.append(x)
    workers = [threading.Thread(target=shutdown_vm_dir, args=(x,)) for x in running]
    for w in workers:
        w.start()
    for w in workers:
        w.join()


actions['wait_for_ssh'] = actions['run'] = wait_for_ssh
actions['shell'] = shell
actions['shutdown'] = shutdown


def real_main(action, vm_spec):
    ret = actions[action](vm_spec)
    if ret is not None:
        print(ret)


def main(args):
    global is_running_remotely, with_gui
    is_running_remotely = args.running_remotely
    with_gui = args.with_gui
    loc = args.location
    if not loc.startswith('ssh:') and not os.path.isabs(loc):
        loc = os.path.join('/vms', loc)
    try:
        real_main(args.action, loc)
    except KeyboardInterrupt:
        raise SystemExit('Exiting because of Ctrl-C')


def setup_parser(parser):
    parser.add_argument(
        'action',
        choices=list(actions),
        help='The action to take. One of: ' + ', '.join(actions))
    parser.add_argument(
        'location', help='The VM location either an ssh:// URL of the form'
        ' ssh://user@host/path/to/vm/dir or just /path/to/vm/dir for local virtual machines.'
    )
    parser.add_argument('--running-remotely', action='store_true', help='For internal use')
    parser.add_argument('--with-gui', action='store_true', help='For internal use')
    parser.set_defaults(func=main)


if __name__ == '__main__':
    import argparse
    parser = argparse.ArgumentParser(
        prog='run.py' if sys.argv[0] == '-' else sys.argv[0],
        description='Control the execution of Virtual Machines')
    setup_parser(parser)
    args = parser.parse_args()
    args.func(args)
