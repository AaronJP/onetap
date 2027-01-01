#!/usr/bin/env bash
# 所有 install_*.sh 共用的辅助函数（不要直接运行）
# 解决中文桌面环境（XDG_DESKTOP_DIR="$HOME/桌面"）与硬编码 $HOME/Desktop 不兼容的问题

# 返回真实的桌面目录：优先 xdg-user-dir，其次 user-dirs.dirs，最后兼容 桌面/Desktop
qcl_desktop_dir() {
  local d=""
  if command -v xdg-user-dir >/dev/null 2>&1; then
    d="$(xdg-user-dir DESKTOP 2>/dev/null || true)"
  fi
  if [ -z "$d" ] || [ "$d" = "$HOME" ]; then
    d="$(grep -m1 '^XDG_DESKTOP_DIR=' "$HOME/.config/user-dirs.dirs" 2>/dev/null \
         | sed -E 's/.*"(.*)".*/\1/' || true)"
    d="${d/\$HOME/$HOME}"
  fi
  if [ -z "$d" ] || [ "$d" = "$HOME" ]; then
    if [ -d "$HOME/桌面" ]; then
      d="$HOME/桌面"
    else
      d="$HOME/Desktop"
    fi
  fi
  printf '%s\n' "$d"
}

# 找到装有系统 apt 依赖（gi / Gtk3 / Xlib）的 Python 解释器。
# 某些环境（如 IDE/容器）PATH 最前面是自带的 Python 3.13，找不到 apt 装的 gi/Xlib，
# 因此优先用 /usr/bin/python3，避免 launched 脚本因解释器不对而崩溃。
qcl_python() {
  local py
  for py in /usr/bin/python3 /usr/local/bin/python3; do
    if [ -x "$py" ] && "$py" -c "import gi, Xlib; gi.require_version('Gtk','3.0'); from gi.repository import Gtk" >/dev/null 2>&1; then
      printf '%s\n' "$py"
      return 0
    fi
  done
  # 回退：遍历 PATH 中的 python3，挑一个能导入 gi 的
  while IFS= read -r py; do
    [ -x "$py" ] || continue
    if "$py" -c "import gi, Xlib; gi.require_version('Gtk','3.0'); from gi.repository import Gtk" >/dev/null 2>&1; then
      printf '%s\n' "$py"
      return 0
    fi
  done < <(type -a -p python3 2>/dev/null)
  if [ -x /usr/bin/python3 ]; then
    printf '%s\n' /usr/bin/python3
  else
    printf '%s\n' "$(command -v python3)"
  fi
}

# 安装 Python 程序：把 shebang 改写成实际的解释器绝对路径，避免受 PATH 劫持影响
qcl_install_py() {
  local src="$1" dst="$2" py
  py="$(qcl_python)"
  mkdir -p "$(dirname "$dst")"
  sed "1s|^#!.*$|#!$py|" "$src" > "$dst"
  chmod 755 "$dst"
}

# 判断某个 apt 包对应的运行依赖是否已安装（用系统解释器检测）
qcl_dep_missing() {
  local pkg="$1" py
  py="$(qcl_python)"
  case "$pkg" in
    xclip)                    command -v xclip >/dev/null 2>&1 ;;
    xdotool)                  command -v xdotool >/dev/null 2>&1 ;;
    x11-utils|xprop)          command -v xprop >/dev/null 2>&1 ;;
    python3-xlib)             "$py" -c "import Xlib" >/dev/null 2>&1 ;;
    python3-gi|gir1.2-gtk-3.0)
      "$py" -c "import gi; gi.require_version('Gtk','3.0'); from gi.repository import Gtk" >/dev/null 2>&1 ;;
    gir1.2-ayatanaappindicator3-0.1)
      "$py" -c "import gi; gi.require_version('AyatanaAppIndicator3','0.1'); from gi.repository import AyatanaAppIndicator3" >/dev/null 2>&1 ;;
    *) return 1 ;;
  esac
}

# 安装缺失的依赖。SKIP_APT=1 时只提示不安装（便于离线/无 sudo 环境只装程序文件）
qcl_ensure_deps() {
  local missing=() pkg
  for pkg in "$@"; do
    qcl_dep_missing "$pkg" || missing+=("$pkg")
  done
  if [ "${#missing[@]}" -eq 0 ]; then
    echo "    依赖齐全，跳过"
    return 0
  fi
  echo "    缺少依赖：${missing[*]}"
  if [ "${SKIP_APT:-0}" = "1" ]; then
    echo "    SKIP_APT=1，跳过系统依赖安装；请手动执行：sudo apt install ${missing[*]}"
    return 0
  fi
  local sudo_cmd=""
  if [ "$(id -u)" -eq 0 ]; then
    sudo_cmd=""
  elif command -v sudo >/dev/null 2>&1; then
    sudo_cmd="sudo"
  else
    echo "错误：安装依赖需要管理员权限，但当前没有 sudo。请手动执行：apt install ${missing[*]}" >&2
    return 1
  fi
  # shellcheck disable=SC2086
  $sudo_cmd apt-get update -qq && $sudo_cmd apt-get install -y "${missing[@]}"
}

# 把 .desktop 启动器放到真实桌面目录（目录不存在时给出提示，不静默失败）
qcl_put_desktop_icon() {
  local src="$1" dest_name="$2" ddir
  ddir="$(qcl_desktop_dir)"
  if [ -d "$ddir" ]; then
    install -m 755 "$src" "$ddir/$dest_name.desktop"
    echo "    桌面图标：$ddir/$dest_name.desktop"
  else
    echo "    提示：桌面目录 $ddir 不存在，未放置桌面图标（应用菜单仍可用）"
  fi
}

# 刷新本地图标缓存
qcl_update_icon_cache() {
  if command -v gtk-update-icon-cache >/dev/null 2>&1; then
    gtk-update-icon-cache -q -f "$HOME/.local/share/icons/hicolor" 2>/dev/null || true
  fi
}

# 在 Cinnamon 中添加/更新一个自定义快捷键
# 用法：qcl_bind_cinnamon_key "名称" "命令" "'<Primary><Alt>q'"
# 注意：Cinnamon 的 binding 键类型是 as（字符串数组），必须写成 ['<Primary><Alt>q']，
#       写成单个字符串会被 Cinnamon 忽略，导致快捷键按了没反应。
qcl_bind_cinnamon_key() {
  local name="$1" command="$2" binding="$3"
  if ! command -v gsettings >/dev/null 2>&1 || ! command -v dconf >/dev/null 2>&1; then
    echo "    跳过快捷键绑定：未找到 gsettings / dconf（仅 Cinnamon 支持）"
    return 0
  fi
  python3 - "$name" "$command" "$binding" <<'PY'
import re
import subprocess
import sys

name, command, raw = sys.argv[1], sys.argv[2], sys.argv[3]
# 归一化出单个按键组合字符串，兼容 "'<Primary><Alt>q'"、"['<Primary><Alt>q']"、'<Primary><Alt>q'
found = re.findall(r"<[^>]*>|[A-Za-z0-9_]+", raw.strip().strip("[]'\""))
key = "".join(found)
if not key:
    print("    跳过快捷键绑定：按键格式无效")
    sys.exit(0)
binding = "['" + key.replace("\\", "\\\\").replace("'", "\\'") + "']"

try:
    cur = subprocess.check_output(
        ["gsettings", "get", "org.cinnamon.desktop.keybindings", "custom-list"],
        text=True, stderr=subprocess.DEVNULL
    ).strip()
except Exception:
    print("    跳过快捷键绑定：当前不是 Cinnamon 或 gsettings 不可用")
    sys.exit(0)
slots = re.findall(r"'([^']+)'", cur)
target = None
for s in slots:
    base = f"/org/cinnamon/desktop/keybindings/custom-keybindings/{s}/"
    try:
        existing = subprocess.check_output(["dconf", "read", base + "name"], text=True).strip().strip("'")
    except Exception:
        continue
    if existing == name:
        target = s
        break
if target is None:
    n = 0
    while f"custom{n}" in slots:
        n += 1
    target = f"custom{n}"
    slots.append(target)

base = f"/org/cinnamon/desktop/keybindings/custom-keybindings/{target}/"

def gv(s):
    return "'" + s.replace("\\", "\\\\").replace("'", "\\'") + "'"

subprocess.run(["dconf", "write", "/org/cinnamon/desktop/keybindings/custom-list",
                "[" + ", ".join(f"'{s}'" for s in slots) + "]"], check=True)
subprocess.run(["dconf", "write", base + "name", gv(name)], check=True)
subprocess.run(["dconf", "write", base + "command", gv(command)], check=True)
subprocess.run(["dconf", "write", base + "binding", binding], check=True)
print(f"    快捷键已绑定：{binding} -> {name}")
PY
}

# 删除 Cinnamon 中指定名称的自定义快捷键（避免与面板自带全局热键重复触发）
qcl_unbind_cinnamon_key() {
  local name="$1"
  if ! command -v gsettings >/dev/null 2>&1 || ! command -v dconf >/dev/null 2>&1; then
    return 0
  fi
  python3 - "$name" <<'PY'
import re
import subprocess
import sys

name = sys.argv[1]
try:
    cur = subprocess.check_output(
        ["gsettings", "get", "org.cinnamon.desktop.keybindings", "custom-list"],
        text=True, stderr=subprocess.DEVNULL
    ).strip()
except Exception:
    sys.exit(0)
slots = re.findall(r"'([^']+)'", cur)
removed = []
for s in slots:
    base = f"/org/cinnamon/desktop/keybindings/custom-keybindings/{s}/"
    try:
        existing = subprocess.check_output(["dconf", "read", base + "name"], text=True).strip().strip("'")
    except Exception:
        continue
    if existing == name:
        for k in ("name", "command", "binding"):
            subprocess.run(["dconf", "reset", base + k], stderr=subprocess.DEVNULL)
        removed.append(s)
if removed:
    left = [s for s in slots if s not in removed]
    subprocess.run(["dconf", "write", "/org/cinnamon/desktop/keybindings/custom-list",
                    "[" + ", ".join(f"'{s}'" for s in left) + "]"], stderr=subprocess.DEVNULL)
    print(f"    已清理 Cinnamon 重复快捷键：{name}（改用面板自带全局热键）")
PY
}
