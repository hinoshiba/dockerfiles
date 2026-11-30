"""Initialize the two Apple-generated network files hidden by a root volume."""
import fcntl
import os
import socket
import stat
import struct
import sys


def network_files(domain):
    # Apple 1.0 configures eth0 from the first attachment and uses its IPv4
    # gateway as the default resolver. All three values are specific to this VM.
    with open('/proc/net/route', encoding='ascii') as routes:
        defaults = [line.split() for line in routes if line.split()[1:2] == ['00000000']]
    if len(defaults) != 1 or defaults[0][0] != 'eth0':
        raise RuntimeError('Unsupported Apple guest network configuration')
    gateway = socket.inet_ntoa(bytes.fromhex(defaults[0][2])[::-1])
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
        request = struct.pack('256s', b'eth0')
        primary = socket.inet_ntoa(fcntl.ioctl(sock, 0x8915, request)[20:24])  # Linux SIOCGIFADDR
    hosts = '127.0.0.1 localhost\n' + primary + ' ' + socket.gethostname() + '\n'
    resolver = 'nameserver ' + gateway + '\n'
    if domain:
        resolver += 'domain ' + domain + '\n'
    return {'hosts': hosts, 'resolv.conf': resolver}


def configure(files):
    root_device = os.stat('/').st_dev
    directory = os.open('/etc', os.O_RDONLY | os.O_NOFOLLOW | os.O_DIRECTORY)
    try:
        if os.fstat(directory).st_dev != root_device:
            raise RuntimeError('Refusing to write to a mounted /etc')
        for name, data in files.items():
            fd = os.open(name, os.O_WRONLY | os.O_CREAT | os.O_NOFOLLOW | os.O_NONBLOCK, 0o644, dir_fd=directory)
            with os.fdopen(fd, 'wb') as destination:
                info = os.fstat(fd)
                if (not stat.S_ISREG(info.st_mode) or info.st_dev != root_device
                        or info.st_uid != 0 or info.st_nlink != 1):
                    raise RuntimeError('Refusing to write to a mounted or linked network file')
                destination.truncate(0)
                destination.write(data.encode('ascii'))
    finally:
        os.close(directory)


if __name__ == '__main__':
    configure(network_files(sys.argv[1]))
    os.execvp(sys.argv[2], sys.argv[2:])
