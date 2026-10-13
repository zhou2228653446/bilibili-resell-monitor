#!/usr/bin/env python3
"""HTTPS 反向代理：把外网的 HTTPS 请求转发到本地 HTTP 服务。

用途：验证「把流量伪装成普通 HTTPS 能否绕过运营商对家宽对外服务的 QoS 限速」。
原理：运营商 DPI 能识别明文 HTTP 的服务响应并限速；TLS 加密后看不到内容，
      与普通网页浏览无法区分，可能就不再触发限速。

用法：
    python https_proxy.py              # 默认 8443 -> 127.0.0.1:8000
    python https_proxy.py 8443 8000    # 自定义端口
"""
import http.server
import os
import socket
import socketserver
import ssl
import sys
import urllib.error
import urllib.request

HERE = os.path.dirname(os.path.abspath(__file__))
CERT = os.path.join(HERE, "cert.pem")
KEY = os.path.join(HERE, "key.pem")

# 默认值。注意：这里绝不能读 sys.argv —— 本模块也会被 web_server.py
# import 后当库用，那时 sys.argv 是看板自己的参数（如 "--port"），
# 在这里 int() 会直接抛 ValueError，导致反代线程反复重启失败。
# 命令行参数只在 main() 里解析。
# 8443 而非 443：家宽的 443 入站被运营商封（本机监听/防火墙都正常，
# 外部访问却是 0），换非常规端口才能从外网进来。
LISTEN_PORT = 8443
UPSTREAM_PORT = 8000
UPSTREAM = "http://127.0.0.1:%d" % UPSTREAM_PORT

# 请求转发时跳过的头（Content-Length 由 urllib 按 body 重新计算）
HOP_BY_HOP = {"host", "content-length", "connection", "transfer-encoding",
              "proxy-authenticate", "proxy-authorization", "te", "trailer",
              "upgrade"}

# 响应转发时跳过的头 —— 注意不含 content-length。
# 曾经误把它当逐跳头过滤掉，客户端拿不到长度只能等连接关闭，
# 20MB 测试文件因此被拖到 349KB/s。
RESP_SKIP = {"transfer-encoding", "connection"}


class ProxyHandler(http.server.BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    # 伪装成常见 Web 服务器，更接近普通网站的流量特征
    server_version = "nginx"
    sys_version = ""

    def log_message(self, fmt, *args):
        pass  # 大文件传输时日志会刷屏

    def _read_body(self):
        length = int(self.headers.get("Content-Length") or 0)
        return self.rfile.read(length) if length else None

    def _proxy(self):
        body = self._read_body()
        req = urllib.request.Request(UPSTREAM + self.path, data=body,
                                     method=self.command)
        for k, v in self.headers.items():
            if k.lower() in HOP_BY_HOP:
                continue
            req.add_header(k, v)

        try:
            resp = urllib.request.urlopen(req, timeout=300)
        except urllib.error.HTTPError as e:
            resp = e
        except Exception as e:
            self.send_error(502, "upstream error: %s" % e)
            return

        try:
            self.send_response(resp.status)
            for k, v in resp.headers.items():
                if k.lower() in RESP_SKIP:
                    continue
                self.send_header(k, v)
            self.end_headers()
            # 流式转发，避免 20MB 测试文件一次性进内存
            while True:
                chunk = resp.read(262144)
                if not chunk:
                    break
                self.wfile.write(chunk)
        except (BrokenPipeError, ConnectionResetError):
            pass
        finally:
            resp.close()

    do_GET = _proxy
    do_POST = _proxy
    do_HEAD = _proxy
    do_PUT = _proxy
    do_DELETE = _proxy
    do_PATCH = _proxy
    do_OPTIONS = _proxy


class ThreadedHTTPServer(socketserver.ThreadingMixIn, http.server.HTTPServer):
    daemon_threads = True
    allow_reuse_address = True


class DualStackServer(ThreadedHTTPServer):
    """监听 :: 同时接受 IPv4 和 IPv6（Windows 默认 IPv6 socket 只收 IPv6）。"""

    address_family = socket.AF_INET6

    def server_bind(self):
        try:
            self.socket.setsockopt(socket.IPPROTO_IPV6, socket.IPV6_V6ONLY, 0)
        except OSError:
            pass
        super().server_bind()

    def get_request(self):
        sock, addr = super().get_request()
        try:
            sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
        except OSError:
            pass
        return sock, addr


def serve(listen_port=None, upstream_port=None):
    """启动 HTTPS 反代并阻塞。可被其他模块 import 后在线程里调用。"""
    global UPSTREAM

    listen_port = int(listen_port or LISTEN_PORT)
    upstream_port = int(upstream_port or UPSTREAM_PORT)
    UPSTREAM = "http://127.0.0.1:%d" % upstream_port

    if not (os.path.exists(CERT) and os.path.exists(KEY)):
        raise RuntimeError("缺少自签证书: %s / %s" % (CERT, KEY))

    httpd = DualStackServer(("::", listen_port), ProxyHandler)
    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    ctx.load_cert_chain(CERT, KEY)
    httpd.socket = ctx.wrap_socket(httpd.socket, server_side=True)
    print("[https-proxy] 监听 %d (HTTPS, 双栈) -> %s" % (listen_port, UPSTREAM))
    sys.stdout.flush()
    httpd.serve_forever()


def main():
    global LISTEN_PORT, UPSTREAM_PORT

    # 只有独立运行时才解析命令行；作为模块被 import 时保持默认值
    if len(sys.argv) > 1:
        LISTEN_PORT = int(sys.argv[1])
    if len(sys.argv) > 2:
        UPSTREAM_PORT = int(sys.argv[2])

    try:
        serve(LISTEN_PORT, UPSTREAM_PORT)
    except RuntimeError as e:
        sys.exit(str(e))


if __name__ == "__main__":
    main()
