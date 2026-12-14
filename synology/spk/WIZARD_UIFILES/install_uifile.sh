#!/bin/sh
# Dynamically generate the install wizard (DSM runs this before
# installation; the JSON written to $SYNOPKG_TEMP_LOGFILE is the UI).
#
# The shared-folder field is an editable combobox: pick an existing
# shared folder, or type a new name to have it created.  Either way
# the single answer key wizard_share_name feeds the data-share
# worker in conf/resource, which grants the package user read/write
# permission on that folder.  No default folder name is preset.
#
# Share enumeration is read-only (names only).  If enumeration or
# python3 is unavailable, a static textfield wizard is emitted
# instead so installation never breaks.

shares=""
if command -v synoshare >/dev/null 2>&1; then
    shares=$(synoshare --enum ALL 2>/dev/null)
fi
if [ -z "$shares" ]; then
    for vol in /volume[0-9]*; do
        [ -d "$vol" ] || continue
        for dir in "$vol"/*; do
            [ -d "$dir" ] || continue
            name=${dir##*/}
            case "$name" in
                @*|'#'*|.*) continue ;;
            esac
            shares="${shares}${name}
"
        done
    done
fi

if command -v python3 >/dev/null 2>&1; then
    NASNE_RESCUE_SHARES="$shares" python3 - > "$SYNOPKG_TEMP_LOGFILE" <<'PYEOF'
import json
import os

names = []
for line in os.environ.get("NASNE_RESCUE_SHARES", "").splitlines():
    name = line.strip()
    if name and name not in names:
        names.append(name)
names.sort()

wizard = [
    {
        "step_title": "@@DISPLAY_NAME@@ の設定",
        "invalid_next_disabled": True,
        "items": [
            {
                "desc": "救出した録画の保存先となる共有フォルダを選んでください。"
                        "既存の共有フォルダから選ぶか、新しい名前を入力すると"
                        "その名前で新規作成します。選んだフォルダにはパッケージ用"
                        "ユーザーへ読み書き権限が付与されます。アンインストール"
                        "しても共有フォルダと救出済みファイルは削除されません。"
            },
            {
                "type": "combobox",
                "subitems": [
                    {
                        "key": "wizard_share_name",
                        "desc": "保存先共有フォルダ (既存から選択、または新規名を入力)",
                        "editable": True,
                        "mode": "local",
                        "displayField": "display",
                        "valueField": "value",
                        "store": {
                            "xtype": "arraystore",
                            "fields": ["display", "value"],
                            "data": [[name, name] for name in names],
                        },
                        "validator": {
                            "allowBlank": False,
                            "regex": {
                                "expr": r"/^[^<>:*/?\"\\]+$/",
                                "errorText": "共有フォルダ名として使えない文字が含まれています",
                            },
                        },
                    }
                ],
            },
            {
                "desc": "Web UI (ポート @@PORT@@) の管理パスワードです。空欄の場合は"
                        "初回アクセス時に Web UI で設定します。DTCP-IP の資格情報"
                        " (証明書・秘密鍵) はインストール後に Web UI から登録します。"
            },
            {
                "type": "password",
                "subitems": [
                    {
                        "key": "wizard_admin_password",
                        "desc": "Web UI パスワード (空欄可、設定する場合は8文字以上)",
                        "validator": {
                            "allowBlank": True,
                            "regex": {
                                "expr": "/^(.{8,})?$/",
                                "errorText": "8文字以上にしてください",
                            },
                        },
                    }
                ],
            },
            {
                "type": "textfield",
                "subitems": [
                    {
                        "key": "wizard_nasne_host",
                        "desc": "nasne のアドレス (空欄で自動発見。例: 192.168.1.10)",
                        "validator": {"allowBlank": True},
                    }
                ],
            },
        ],
    }
]
print(json.dumps(wizard, ensure_ascii=False))
PYEOF
    if [ -s "$SYNOPKG_TEMP_LOGFILE" ]; then
        exit 0
    fi
fi

# Fallback: static wizard with a plain text field (no preset name).
cat > "$SYNOPKG_TEMP_LOGFILE" <<'EOF'
[
    {
        "step_title": "@@DISPLAY_NAME@@ の設定",
        "invalid_next_disabled": true,
        "items": [
            {
                "desc": "救出した録画の保存先となる共有フォルダ名を入力してください。既存の共有フォルダ名を指定した場合はそのフォルダに保存し、新しい名前の場合はその名前で新規作成します。パッケージ用ユーザーへ読み書き権限が付与されます。アンインストールしても共有フォルダと救出済みファイルは削除されません。"
            },
            {
                "type": "textfield",
                "subitems": [
                    {
                        "key": "wizard_share_name",
                        "desc": "保存先共有フォルダ名 (既存名または新規名)",
                        "validator": {
                            "allowBlank": false,
                            "regex": {
                                "expr": "/^[^<>:*/?\"\\\\]+$/",
                                "errorText": "共有フォルダ名として使えない文字が含まれています"
                            }
                        }
                    }
                ]
            },
            {
                "desc": "Web UI (ポート @@PORT@@) の管理パスワードです。空欄の場合は初回アクセス時に Web UI で設定します。DTCP-IP の資格情報 (証明書・秘密鍵) はインストール後に Web UI から登録します。"
            },
            {
                "type": "password",
                "subitems": [
                    {
                        "key": "wizard_admin_password",
                        "desc": "Web UI パスワード (空欄可、設定する場合は8文字以上)",
                        "validator": {
                            "allowBlank": true,
                            "regex": {
                                "expr": "/^(.{8,})?$/",
                                "errorText": "8文字以上にしてください"
                            }
                        }
                    }
                ]
            },
            {
                "type": "textfield",
                "subitems": [
                    {
                        "key": "wizard_nasne_host",
                        "desc": "nasne のアドレス (空欄で自動発見。例: 192.168.1.10)",
                        "validator": {
                            "allowBlank": true
                        }
                    }
                ]
            }
        ]
    }
]
EOF
exit 0
