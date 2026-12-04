#!/data/data/com.termux/files/usr/bin/bash
# ============================================================
# LLM Nexus 手机端一键部署脚本（Termux / Android）
# 用法：bash install-termux.sh
# ============================================================
set -e

RED='\033[0;31m'; GREEN='\033[0;32m'; CYAN='\033[0;36m'; YELLOW='\033[1;33m'; NC='\033[0m'
info(){ echo -e "${CYAN}[*]${NC} $1"; }
ok(){ echo -e "${GREEN}[✓]${NC} $1"; }
warn(){ echo -e "${YELLOW}[!]${NC} $1"; }
err(){ echo -e "${RED}[✗]${NC} $1"; }

REPO="https://github.com/SPtY-DuDu/llm-nexus.git"
DEST="$HOME/llm-nexus"

echo ""
echo -e "${GREEN}════════════════════════════════════════${NC}"
echo -e "${GREEN}   ⚡  LLM Nexus 手机控制台 安装器${NC}"
echo -e "${GREEN}════════════════════════════════════════${NC}"
echo ""

# 1. 基础环境
info "检查 Python..."
if ! command -v python3 >/dev/null 2>&1; then
  info "安装 Python..."
  pkg update -y && pkg install -y python3 git
fi
PYVER=$(python3 --version)
ok "Python 就绪: $PYVER"

# 2. 获取代码
if [ -d "$DEST/.git" ]; then
  info "检测到已有安装，更新中..."
  cd "$DEST" && git pull --ff-only 2>/dev/null || warn "更新失败，使用本地版本"
else
  info "下载代码到 $DEST ..."
  git clone --depth 1 "$REPO" "$DEST"
fi
cd "$DEST"
ok "代码就绪"

# 3. 生成配置（交互式填 key）
CONFIG="$DEST/config.json"
if [ ! -f "$CONFIG" ]; then
  info "首次运行，生成配置文件..."
  cp examples/config.json "$CONFIG"
  echo ""
  warn "请用编辑器打开 config.json 填入你的 API key："
  echo "     $CONFIG"
  echo ""
  echo "  示例：nano $CONFIG"
  echo "  或者：vim $ CONFIG"
  echo ""
  read -r -p "  已填好 key 了吗？(y/N): " ans
  case "$ans" in
    y|Y|yes|YES) ok "配置已确认" ;;
    *) warn "稍后可随时编辑 $CONFIG" ;;
  esac
else
  ok "使用已有配置: $CONFIG"
fi

# 4. 校验
info "校验配置..."
if python3 -m nexus check -c "$CONFIG" 2>/dev/null; then
  ok "配置有效"
else
  warn "配置校验未通过（可能是占位 key），仍可启动测试界面"
fi

# 5. 写入启动脚本
LAUNCH="$DEST/start.sh"
cat > "$LAUNCH" <<'EOS'
#!/data/data/com.termux/files/usr/bin/bash
cd "$(dirname "$0")"
HOST=$(python3 -c "import json;print(json.load(open('config.json')).get('listen_host','0.0.0.0'))" 2>/dev/null || echo 0.0.0.0)
PORT=$(python3 -c "import json;print(json.load(open('config.json')).get('listen_port',8080))" 2>/dev/null || echo 8080)
echo "⚡ LLM Nexus 启动中..."
echo "   控制台: http://127.0.0.1:$PORT/dashboard"
echo "   手机浏览器打开上面的地址 → 菜单 → 添加到主屏幕"
echo "   按 Ctrl+C 停止"
exec python3 -m nexus run -c config.json --host "$HOST" --port "$PORT"
EOS
chmod +x "$LAUNCH"
ok "启动脚本就绪: $LAUNCH"

# 6. 局域网访问提示
IP=$(ip -4 addr show wlan0 2>/dev/null | grep -oP 'inet \K[\d.]+' | head -1)
echo ""
echo -e "${GREEN}════════════════════════════════════════${NC}"
ok "安装完成！"
echo ""
echo -e "  ${CYAN}启动：${NC}  bash $LAUNCH"
echo -e "  ${CYAN}本机：${NC}  http://127.0.0.1:8080/dashboard"
if [ -n "$IP" ]; then
  echo -e "  ${CYAN}局域网：${NC}http://$IP:8080/dashboard"
fi
echo ""
echo -e "  ${YELLOW}添加到桌面：${NC}浏览器打开控制台 → 菜单 → 添加到主屏幕"
echo -e "  ${YELLOW}效果：${NC}全屏 PWA 应用，离线可用，实时数据"
echo -e "${GREEN}════════════════════════════════════════${NC}"
echo ""

read -r -p "现在立即启动？(y/N): " run
case "$run" in
  y|Y|yes|YES) bash "$LAUNCH" ;;
esac
