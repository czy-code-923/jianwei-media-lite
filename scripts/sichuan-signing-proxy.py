#!/usr/bin/env python3
"""Small private CONNECT tunnel for 115 signing and anonymous CDN checks."""
import argparse
import ipaddress
import re
import select
import socket
import socketserver
import struct
import subprocess
import sys
import threading
import time


CONNECT = re.compile(rb'CONNECT (proapi\.115\.com|[a-z0-9-]{1,63}\.115cdn\.net):443 HTTP/1\.[01]\r\n', re.I)
SLOTS = threading.BoundedSemaphore(2)


def addresses(host, resolver):
    if resolver:
        command = (f"Resolve-DnsName -Name '{host}' -Type A -Server '{resolver}' "
                   "-DnsOnly -NoHostsFile -QuickTimeout | Where-Object {$_.Type -eq 'A'} | "
                   "Select-Object -ExpandProperty IPAddress")
        results = subprocess.run(['powershell.exe', '-NoProfile', '-NonInteractive', '-Command', command],
                                 capture_output=True, text=True, timeout=3, check=True).stdout.split()
    else:
        results = [row[4][0] for row in socket.getaddrinfo(host, 443, socket.AF_INET, socket.SOCK_STREAM)]
    return [value for value in dict.fromkeys(results) if ipaddress.ip_address(value).is_global]


class Handler(socketserver.StreamRequestHandler):
    def handle(self):
        if not SLOTS.acquire(blocking=False):
            return
        try:
            self.tunnel()
        except (OSError, ValueError, subprocess.SubprocessError):
            return
        finally:
            SLOTS.release()

    def tunnel(self):
        self.connection.settimeout(3)
        line = self.rfile.readline(1024)
        request = CONNECT.fullmatch(line)
        if not request:
            return
        # Consume only a short HTTP CONNECT preamble. HTTPS remains opaque.
        for _ in range(20):
            line = self.rfile.readline(512)
            if line == b'\r\n':
                break
            if not line.endswith(b'\r\n'):
                return
        else:
            return
        opts = self.server.options
        host = request[1].decode('ascii').lower()
        targets = addresses(host, opts.resolver)[:4]
        for target in targets:
            with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as upstream:
                upstream.settimeout(1)
                if opts.interface_index:
                    upstream.setsockopt(socket.IPPROTO_IP, 31, struct.pack('!I', opts.interface_index))
                if opts.source_address:
                    upstream.bind((str(opts.source_address), 0))
                try:
                    upstream.connect((target, 443))
                except OSError:
                    continue
                self.connection.sendall(b'HTTP/1.1 200 Connection Established\r\n\r\n')
                end = time.monotonic()+12
                while time.monotonic()<end:
                    ready, _, _ = select.select([self.connection, upstream], [], [], 2)
                    for incoming in ready:
                        chunk = incoming.recv(32768)
                        if not chunk:
                            return
                        outgoing = upstream if incoming is self.connection else self.connection
                        outgoing.sendall(chunk)
                return


class ProxyServer(socketserver.ThreadingTCPServer):
    daemon_threads = True
    allow_reuse_address = True

    def verify_request(self, request, peer):
        return ipaddress.ip_address(peer[0]) == self.options.peer


def main():
    parser = argparse.ArgumentParser(description='通过四川 IPv4 出口连接 115 取链和校验接口')
    parser.add_argument('--listen', type=ipaddress.IPv4Address, default=ipaddress.IPv4Address('127.0.0.1'))
    parser.add_argument('--port', type=int, default=17843)
    parser.add_argument('--peer', type=ipaddress.IPv4Address, default=ipaddress.IPv4Address('127.0.0.1'))
    parser.add_argument('--source-address', type=ipaddress.IPv4Address)
    parser.add_argument('--interface-index', type=int)
    parser.add_argument('--resolver', type=ipaddress.IPv4Address, help='Windows 指定可返回真实 A 记录的 DNS')
    args = parser.parse_args()
    if not args.listen.is_private or args.listen.is_unspecified or not args.peer.is_private or args.peer.is_unspecified:
        parser.error('只允许在回环或指定专用私网地址上提供给一个私网对端')
    if sys.platform != 'win32' and (args.interface_index or args.resolver):
        parser.error('--interface-index 和 --resolver 仅支持 Windows')
    with ProxyServer((str(args.listen), args.port), Handler) as server:
        server.options = args
        server.serve_forever()


if __name__ == '__main__':
    main()
