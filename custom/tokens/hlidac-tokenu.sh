#!/usr/bin/env bash
# Hlídač přihlášení kanálů v Postizu (postiz.dremkova.com) — 29. 11. 2026.
# Důvod: Facebook 29. 11. zneplatnil všechny relace majitelky (chyba 190/460) a Postiz by tiše přestal publikovat.
# Každou hodinu (cron /etc/cron.d/postiz-hlidac-tokenu) ověří token každého Meta kanálu přes Graph API (jen čtení id),
# a když se seznam nefunkčních kanálů změní, pošle zprávu do Telegramu (bot HledámÚklidu → admin chat majitelky).
# Každý den v 17:00 připomene kanály, které pořád nefungují. Tokeny nikdy nevypisuje.
# 1. 12. 2026: vynechává organizace Gutiva a GET24 (zastavené projekty) a před kontrolou dělá ÚDRŽBU
# (custom/tokens/refresh_meta_tokens.py z forku Postizu): mrtvé kanály opraví z posledního platného přihlášení
# (stačí znovu připojit JEDEN kanál), funkčním posune Postiz expiraci (jinak by po 59 dnech vynutil reconnect)
# a 14 dní předem hlásí (v 10:00) konec přístupu Facebooku k datům. Zdroj: fork custom/tokens/hlidac-tokenu.sh.
set -u
STAV_DIR=/var/lib/postiz-hlidac
mkdir -p "$STAV_DIR"
STAV="$STAV_DIR/nefunkcni.txt"
LOG="$STAV_DIR/hlidac.log"

PU=$(docker exec postiz-postgres printenv POSTGRES_USER)
PD=$(docker exec postiz-postgres printenv POSTGRES_DB)

UDRZBA=$(python3 /opt/postiz/custom/tokens/refresh_meta_tokens.py --apply --skip-org Gutiva,GET24 \
  --renew-before-days 14 --extend-days 14 2>&1 | sed -E 's/(EAA|IGAA)[A-Za-z0-9]+/\1…/g')
OPRAVENO=$(printf '%s\n' "$UDRZBA" | grep -cE '^(repair|renew) ')
PRODLOUZENO=$(printf '%s\n' "$UDRZBA" | grep -cE '^extend ')
KONEC_PRISTUPU=$(printf '%s\n' "$UDRZBA" | sed -n 's/^WARN data-access //p' | head -1)
if [ "$OPRAVENO" -gt 0 ] || [ "$PRODLOUZENO" -gt 0 ]; then
  echo "$(date '+%F %T') údržba: opraveno $OPRAVENO, prodlouženo $PRODLOUZENO" >> "$LOG"
fi

NOVE=$(mktemp)
docker exec postiz-postgres psql -U "$PU" -d "$PD" -X -A -t -F $'\x1f' -c \
  "select replace(name, E'\n', ' '), \"providerIdentifier\", \"internalId\", token from \"Integration\"
   where \"deletedAt\" is null and disabled = false and \"organizationId\" not in (select id from \"Organization\" where name in ('Gutiva','GET24')) and \"providerIdentifier\" in ('facebook','instagram','instagram-standalone')
   order by \"providerIdentifier\", name" |
while IFS=$'\x1f' read -r NAME PROV IID ALL; do
  TOK="${ALL%%___*}"
  if [ "$PROV" = "instagram-standalone" ]; then URL="https://graph.instagram.com/v21.0/me?fields=id"; else URL="https://graph.facebook.com/v21.0/$IID?fields=id"; fi
  R=$(curl -s -m 20 -G "$URL" --data-urlencode "access_token=$TOK")
  if echo "$R" | grep -q '"error"'; then
    KOD=$(echo "$R" | python3 -c 'import sys,json; e=json.load(sys.stdin)["error"]; print(e.get("code"), e.get("error_subcode") or "")' 2>/dev/null)
    # 4/17/32/613 = limit volání, ne neplatné přihlášení → nehlásit
    case "$KOD" in 4\ *|17\ *|32\ *|613\ *) continue ;; esac
    echo "$PROV: $NAME (chyba $KOD)" >> "$NOVE"
  fi
done
sort -o "$NOVE" "$NOVE"

poslat() {
  local TEXT="$1"
  local HT; HT=$(grep -h '^TELEGRAM_BOT_TOKEN=' /opt/hledamuklid/.env /opt/hledamuklid/.env.production 2>/dev/null | head -1 | cut -d= -f2- | tr -d '"')
  local HU; HU=$(docker exec hledamuklid-postgres printenv POSTGRES_USER 2>/dev/null || echo hledamuklid)
  local CHAT; CHAT=$(docker exec hledamuklid-postgres psql -U "$HU" -d hledamuklid -X -A -t -c "select value from platform_settings where key = 'telegram_admin_chat_id'" 2>/dev/null | tr -d '[:space:]')
  [ -n "$HT" ] && [ -n "$CHAT" ] || { echo "$(date '+%F %T') Telegram nenastaven (token/chat)" >> "$LOG"; return 1; }
  curl -s -m 20 "https://api.telegram.org/bot$HT/sendMessage" --data-urlencode "chat_id=$CHAT" --data-urlencode "text=$TEXT" -o /dev/null -w '%{http_code}'
}

POCET=$(wc -l < "$NOVE")
HODINA=$(date +%H)
if ! cmp -s "$NOVE" "$STAV" 2>/dev/null; then
  if [ "$POCET" -gt 0 ]; then
    TEXT="⚠️ Postiz: přestalo fungovat přihlášení $POCET kanálů. Příspěvky na ně nevyjdou.

$(cat "$NOVE")

Oprava: v postiz.dremkova.com znovu připojte JEDEN kanál (kterýkoli: klik na avatar s „!“ nebo Add Channel → stejná stránka) a přihlaste se přes Facebook. Ostatní kanály se do hodiny opraví samy."
  else
    TEXT="✅ Postiz: všechny kanály jsou zase přihlášené."
    [ "$OPRAVENO" -gt 0 ] && TEXT="$TEXT Automaticky opraveno: $OPRAVENO."
  fi
  KOD=$(poslat "$TEXT"); echo "$(date '+%F %T') změna, nefunkčních $POCET, telegram $KOD" >> "$LOG"
  cp "$NOVE" "$STAV"
elif [ "$POCET" -gt 0 ] && [ "$HODINA" = "17" ]; then
  KOD=$(poslat "⏰ Postiz: pořád nefunguje přihlášení $POCET kanálů (příspěvky na ně nevycházejí):

$(cat "$NOVE")

Stačí znovu připojit JEDEN kanál v postiz.dremkova.com, ostatní se opraví samy."); echo "$(date '+%F %T') připomínka, nefunkčních $POCET, telegram $KOD" >> "$LOG"
else
  echo "$(date '+%F %T') beze změny, nefunkčních $POCET" >> "$LOG"
fi
if [ -n "$KONEC_PRISTUPU" ] && [ "$HODINA" = "10" ]; then
  KOD=$(poslat "⏳ Postiz: $KONEC_PRISTUPU skončí Facebooku přístup k vašim stránkám a Instagramům (Meta ho dává na 90 dní od přihlášení). Do té doby se v postiz.dremkova.com znovu přihlaste u JEDNOHO kanálu (kterýkoli, Add Channel → stejná stránka). Ostatní obnovím automaticky do hodiny.")
  echo "$(date '+%F %T') varování: přístup končí $KONEC_PRISTUPU, telegram $KOD" >> "$LOG"
fi
# Meta: ověření appky Postiz Dremkova (Access verification) do 15. 12. 2026 — bez něj může Meta omezit publikování.
# Připomínka 3.–15. 12. v 10:00, dokud neexistuje $STAV_DIR/meta-overeni-odeslano (touch po odeslání formuláře).
DNES=$(date +%Y%m%d)
if [ "$HODINA" = "10" ] && [ "$DNES" -ge 20261203 ] && [ "$DNES" -le 20261215 ] && [ ! -f "$STAV_DIR/meta-overeni-odeslano" ]; then
  KOD=$(poslat "📋 Meta: do 15. 12. je potřeba odeslat ověření appky Postiz Dremkova (Access verification). Bez něj může Meta Postizu omezit Facebook a Instagram u všech značek. Potřebuje hotový web dremkova.com se službou správy sociálních sítí a s IČO a sídlem. Podklady: Desktop\\Dremkova WEB\\META-OVERENI-POZADAVKY.md")
  echo "$(date '+%F %T') připomínka ověření Mety, telegram $KOD" >> "$LOG"
fi
rm -f "$NOVE"
