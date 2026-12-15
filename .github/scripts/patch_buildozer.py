#!/usr/bin/env python3
"""兼容补丁：修复 buildozer 新版自动挑选 build-tools 的 bug。

问题：buildozer/targets/android.py 用 packaging.version 解析 sdkmanager 列出的
最新 build-tools "38.0.0-rc1"，标准化成 Version("38.0.0rc1") 后再拼回包名
"build-tools;38.0.0rc1"，而 SDK 仓库实际包名带连字符 "38.0.0-rc1"，
sdkmanager 找不到 → build-tools 目录空 → Aidl 缺失 → 构建中止。

补丁：不再自动选最新版，改为读取 buildozer.spec 的 android.build_tools
（本项目固定 34.0.0，与 android.api=34 对应）。
"""
import pathlib

import buildozer.targets.android as target

OLD = "latest_v_build_tools = sorted(available_v_build_tools)[-1]"
NEW = (
    'latest_v_build_tools = parse(self.buildozer.config.get('
    '"app", "android.build_tools", fallback="34.0.0"))'
)

path = pathlib.Path(target.__file__)
source = path.read_text(encoding="utf-8")
if NEW in source:
    print("[patch_buildozer] already patched")
elif OLD in source:
    path.write_text(source.replace(OLD, NEW), encoding="utf-8")
    print(f"[patch_buildozer] patched {path}")
else:
    raise SystemExit(
        "[patch_buildozer] buildozer source changed; update this workaround"
    )
