#!/usr/bin/env bash
# preflight.sh — локальный прогон перед push (наряд #824 PREFLIGHT-1, диспатч #826).
#
# Гоняет тот же офлайн-набор, что CI офиса, ПЛЮС чек известных дрейфов —
# чтобы «первый прогон красный» умирал локально, а не на CI.
# Правило волны (#826): push ветки волны разрешён только после зелёного
# preflight. Правило исполняет агент-исполнитель наряда.
#
# Использование:
#   scripts/preflight.sh              # полный прогон (дрейфы + весь pytest)
#   scripts/preflight.sh --fast       # дрейфы + быстрые чеки CI, без полного pytest
#   scripts/preflight.sh --drift-only # только чек дрейфов (секунды)
#   scripts/preflight.sh --fix        # автосинк по списку (инвентарь §2.1/§2.4),
#                                     # правки в worktree, дифф на ревью
#
# Границы наряда: CI-конфиг не переписывается, ни один гейт не ослабляется,
# Metalogos-preflight (61 чек) не трогается.

set -u
cd "$(dirname "$0")/.." || exit 2

FAST=0; DRIFT_ONLY=0; FIX=0
for arg in "$@"; do
  case "$arg" in
    --fast) FAST=1 ;;
    --drift-only) DRIFT_ONLY=1 ;;
    --fix) FIX=1 ;;
    *) echo "неизвестный флаг: $arg (доступны --fast, --drift-only, --fix)"; exit 2 ;;
  esac
done

declare -a FAILED=()
declare -a STATUS=()

_pass() { STATUS+=("PASS $1"); }
_fail() { STATUS+=("FAIL $1"); FAILED+=("$1"); }
_warn() { STATUS+=("WARN $1"); }

# ── Этап 0: свежесть ветки (CI «Branch freshness» — blocking) ──────────────
if git fetch origin main >/dev/null 2>&1; then
  if git merge-base --is-ancestor origin/main HEAD; then
    _pass "freshness (HEAD содержит origin/main)"
  else
    _fail "freshness (ветка отстала от origin/main — git rebase origin/main)"
  fi
else
  _warn "freshness (git fetch недоступен — офлайн; CI всё равно проверит)"
fi

# ── Этап 1: дрейфы (#824: сгенерированные блоки, счётчики, нумерация, манифест;
# #832: полный прогон — с ретир-цензом: deadcall + dead_pattern_registry, WARN) ──
if [ "$FIX" -eq 1 ]; then
  echo "── автосинк по списку (правки в worktree, дифф на ревью) ──"
  python3 scripts/preflight_drift.py fix || _fail "drift-fix"
  echo "── повторный чек после синка ──"
fi
RETIRE_ARG=""
if [ "$FAST" -eq 0 ] && [ "$DRIFT_ONLY" -eq 0 ]; then
  # полный preflight: ретир-ценз с registry (~минуты); fast/drift-only — только
  # быстрая deadcall-часть (секундные режимы остаются секундными)
  RETIRE_ARG="--retire"
fi
if python3 scripts/preflight_drift.py check $RETIRE_ARG; then
  _pass "drift (инвентарь §1/§2.1/§2.4, skills-manifest, ADR-нумерация, ретир-ценз #832: WARN)"
else
  _fail "drift (см. DRIFT-строки выше; автосинк — scripts/preflight.sh --fix)"
fi
[ "$DRIFT_ONLY" -eq 1 ] && { printf '%s\n' "${STATUS[@]}"; [ ${#FAILED[@]} -eq 0 ]; exit $?; }

# ── Этап 2: Metalogos syntax check (как CI) ────────────────────────────────
chmod +x bin/mlog 2>/dev/null
MLOG_OUT=$(./bin/mlog check app.mlog 2>&1); MLOG_RC=$?
echo "$MLOG_OUT" | tail -2
if echo "$MLOG_OUT" | grep -q "parse error"; then
  _fail "mlog-check (parse error в app.mlog)"
elif [ "$MLOG_RC" -ne 0 ]; then
  _warn "mlog-check (rc=$MLOG_RC без parse error — как CI, не FAIL)"
else
  _pass "mlog-check"
fi

# ── Этап 3: FO-007 error hygiene (как CI) ──────────────────────────────────
if python3 scripts/check_silent_excepts.py >/dev/null 2>&1; then
  _pass "silent-excepts (FO-007)"
else
  _fail "silent-excepts (FO-007)"
fi

# ── Этап 4: version consistency (как CI) ───────────────────────────────────
BINARY_VER=$(./bin/mlog --version 2>/dev/null | head -1 | awk '{print $3}')
DOCKERFILE_VER=$(grep -oP 'Metalogos v\K[0-9]+\.[0-9]+\.[0-9]+' Dockerfile 2>/dev/null)
if [ -z "$DOCKERFILE_VER" ]; then
  _warn "version (в Dockerfile нет Metalogos v — как CI WARN)"
elif [ "$BINARY_VER" != "$DOCKERFILE_VER" ]; then
  _fail "version (бинарь $BINARY_VER != Dockerfile $DOCKERFILE_VER)"
else
  _pass "version ($BINARY_VER)"
fi

# ── Этап 5: SEC-3 webhook secret (как CI) ──────────────────────────────────
if TELEGRAM_WEBHOOK_SECRET=test-secret-123 python3 scripts/test_sec3.py >/dev/null 2>&1; then
  _pass "sec3-webhook"
else
  _fail "sec3-webhook"
fi

# ── Этап 6: полный офлайн-набор тестов ─────────────────────────────────────
if [ "$FAST" -eq 1 ]; then
  _warn "pytest (--fast — полный набор пропущен; перед push гоняй без --fast)"
else
  echo "── pytest tests/ (полный офлайн-набор; несколько минут) ──"
  if python3 -m pytest tests/ -q --tb=short; then
    _pass "pytest (полный офлайн-набор)"
  else
    _fail "pytest"
  fi
fi

echo "────────────────────────────────────────────"
printf '%s\n' "${STATUS[@]}"
if [ ${#FAILED[@]} -eq 0 ]; then
  echo "PREFLIGHT: OK — push разрешён (правило волны #826)"
  exit 0
fi
echo "PREFLIGHT: FAIL (${FAILED[*]}) — push запрещён до починки"
exit 1
