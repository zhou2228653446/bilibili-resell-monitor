#!/usr/bin/env python3
"""HTTPS 反向代理：把外网的 HTTPS 请求转发到本地 HTTP 服务。

用途：运营商对家庭宽带对外提供的**明文 HTTP 服务**做 QoS 限速（本机实测
明文 2.5MB/s 且中途掉速，加密后 9.24MB/s 且全程稳定）。套上 TLS 后流量与
普通网页无法区分，绕开限速。

端口要用 8443 这类非常规端口：443 入站被运营商封（本机监听、防火墙都正常，
外网却是 curl(7) 连接被拒）。

可同时服务多组端口，格式"监听端口:上游端口"，逗号分隔：
    HTTPS_PROXY_ROUTES=8443:8000,8444:5280

用法：
    python https_proxy.py                      # 用环境变量或默认 8443:8000
    python https_proxy.py 8443:8000 8444:5280  # 命令行指定
"""
import http.server
import os
import socket
import socketserver
import ssl
import sys
import threading
import urllib.error
import urllib.request

HERE = os.path.dirname(os.path.abspath(__file__))
CERT = os.path.join(HERE, "cert.pem")
KEY = os.path.join(HERE, "key.pem")

# 默认路由：8443 转发到 8000（看板）。第二个服务由 web_server.py 通过
# HTTPS_PROXY_ROUTES 环境变量追加。
DEFAULT_ROUTES = "8443:8000"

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

    # 由 make_handler() 按上游端口覆写
    UPSTREAM = "http://127.0.0.1:8000"

    def log_message(self, fmt, *args):
        pass  # 大文件传输时日志会刷屏

    def _read_body(self):
        length = int(self.headers.get("Content-Length") or 0)
        return self.rfile.read(length) if length else None

    def _proxy(self):
        body = self._read_body()
        req = urllib.request.Request(self.UPSTREAM + self.path, data=body,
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
            # 流式转发，避免大文件一次性进内存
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


def make_handler(upstream_port):
    """为每个上游端口生成独立的 Handler 子类（各自持有自己的 UPSTREAM）。"""

    class Handler(ProxyHandler):
        UPSTREAM = "http://127.0.0.1:%d" % upstream_port

    return Handler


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


def parse_routes(spec):
    """把 "8443:8000,8444:5280" 解析成 [(8443, 8000), (8444, 5280)]。"""
    routes = []
    for part in spec.split(","):
        part = part.strip()
        if not part:
            continue
        if ":" not in part:
            raise ValueError("路由格式应为 监听端口:上游端口，收到: %s" % part)
        listen, upstream = part.split(":", 1)
        routes.append((int(listen), int(upstream)))
    if not routes:
        raise ValueError("未配置任何路由")
    return routes


def serve(routes=None):
    """启动全部 HTTPS 反代并阻塞。routes 形如 [(8443, 8000), (8444, 5280)]。"""
    if routes is None:
        routes = parse_routes(os.environ.get("HTTPS_PROXY_ROUTES",
                                             DEFAULT_ROUTES))

    if not (os.path.exists(CERT) and os.path.exists(KEY)):
        raise RuntimeError("缺少自签证书: %s / %s" % (CERT, KEY))

    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    ctx.load_cert_chain(CERT, KEY)

    servers = []
    for listen_port, upstream_port in routes:
        httpd = DualStackServer(("::", listen_port),
                                make_handler(upstream_port))
        httpd.socket = ctx.wrap_socket(httpd.socket, server_side=True)
        servers.append((listen_port, upstream_port, httpd))
        print("[https-proxy] 监听 %d (HTTPS, 双栈) -> http://127.0.0.1:%d"
              % (listen_port, upstream_port))
    sys.stdout.flush()

    # 除第一个外都放后台线程；主线程跑第一个，保持进程不退出
    for _, _, httpd in servers[1:]:
        threading.Thread(target=httpd.serve_forever, daemon=True).start()

    servers[0][2].serve_forever()


def main():
    # 只有独立运行时才解析命令行。模块级绝不能读 sys.argv —— 被 web_server.py
    # import 时 argv 是看板自己的参数（如 "--port"），int() 会抛 ValueError。
    args = sys.argv[1:]
    routes = parse_routes(",".join(args)) if args else None
    try:
        serve(routes)
    except (RuntimeError, ValueError) as e:
        sys.exit(str(e))


if __name__ == "__main__":
    main()
