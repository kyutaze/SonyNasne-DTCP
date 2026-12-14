#!/bin/sh
# Dynamically generate the install wizard (DSM runs this before
# installation; the JSON written to $SYNOPKG_TEMP_LOGFILE is the UI).
#
# The shared-folder field is an editable combobox: pick an existing
# shared folder, or type a new name to have it created.  The answer
# key wizard_share_name feeds the data-share worker in
# conf/resource, which grants the package user read/write
# permission on that folder.
#
# Default destination (Issue #5): when the user home service is on
# and the installing user's home folder exists, the wizard presets
# the "homes" shared folder plus a subfolder field preset to the
# installing user's name, i.e. homes/<username>.  data-share can
# only name a shared folder, not a path inside it, so the subfolder
# part is a separate answer (wizard_share_subdir) that postinst
# stores in settings and the manager appends to the share path.
# The installing user comes from SYNOPKG_USERNAME, which DSM sets
# for package scripts.  When no home folder is available the field
# is preset to a new folder named after the package instead; either
# way the field is never left empty, so browser autofill cannot
# silently turn it into a shared folder named after the user (the
# accident reported in Issue #5).  Both fields stay editable.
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

# Installing user's home folder, if the home service provides one.
home_user=""
if [ -n "$SYNOPKG_USERNAME" ] \
        && printf '%s\n' "$shares" | grep -qx 'homes'; then
    for vol in /volume[0-9]*; do
        if [ -d "$vol/homes/$SYNOPKG_USERNAME" ]; then
            home_user="$SYNOPKG_USERNAME"
            break
        fi
    done
fi

if command -v python3 >/dev/null 2>&1; then
    NASNE_RESCUE_SHARES="$shares" NASNE_RESCUE_HOME_USER="$home_user" \
        python3 - > "$SYNOPKG_TEMP_LOGFILE" <<'PYEOF'
import json
import os

names = []
for line in os.environ.get("NASNE_RESCUE_SHARES", "").splitlines():
    name = line.strip()
    if name and name not in names:
        names.append(name)
names.sort()

home_user = os.environ.get("NASNE_RESCUE_HOME_USER", "").strip()
if home_user and "homes" in names:
    # Default: homes/<installing user>.  Keep "homes" at the head
    # of the candidate list so the preset is visible first.
    default_share = "homes"
    default_subdir = home_user
    names.remove("homes")
    names.insert(0, "homes")
    default_note = ("初期値は、インストールしているユーザーのホームフォルダ"
                    " (homes/" + home_user + ") です。homes を選ぶ場合は"
                    "サブフォルダにユーザー名が必要です (homes 直下には"
                    "保存しません)。")
    # DS216j rendered this textfield empty despite defaultValue
    # (v0.5.1); make it required in the homes case so an empty
    # field blocks the wizard instead of silently meaning
    # homes root.  postinst also fills it from SYNOPKG_USERNAME
    # as a second line of defence.
    subdir_allow_blank = False
    subdir_desc = ("保存先サブフォルダ (homes の場合はユーザー名、必須)")
else:
    # No home folder to preset: preset a new package-named folder
    # so the field is never empty (browser autofill guard).
    default_share = "@@PACKAGE@@"
    default_subdir = ""
    default_note = ("初期値は、新規作成される共有フォルダ @@PACKAGE@@ です。")
    subdir_allow_blank = True
    subdir_desc = "保存先サブフォルダ (共有フォルダ内のフォルダ名、空欄可)"

wizard = [
    {
        "step_title": "@@DISPLAY_NAME@@ の設定",
        "invalid_next_disabled": True,
        "items": [
            {
                "desc": "救出した録画の保存先を選んでください。" + default_note
                        + "既存の共有フォルダから選ぶか、新しい名前を入力すると"
                        "その名前で新規作成します。保存先サブフォルダを指定すると"
                        "共有フォルダ内のそのフォルダに保存します (空欄なら共有"
                        "フォルダ直下)。選んだ共有フォルダにはパッケージ用"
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
                        "defaultValue": default_share,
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
                "type": "textfield",
                "subitems": [
                    {
                        "key": "wizard_share_subdir",
                        "desc": subdir_desc,
                        "defaultValue": default_subdir,
                        "emptyText": default_subdir,
                        "validator": {
                            "allowBlank": subdir_allow_blank,
                            "regex": {
                                "expr": r"/^([^<>:*?\"\\]+(\/[^<>:*?\"\\]+)*)?$/",
                                "errorText": "サブフォルダ名として使えない文字が含まれています",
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

# Fallback: static wizard with plain text fields, preset to a new
# package-named folder so the field is never empty.
cat > "$SYNOPKG_TEMP_LOGFILE" <<'EOF'
[
    {
        "step_title": "@@DISPLAY_NAME@@ の設定",
        "invalid_next_disabled": true,
        "items": [
            {
                "desc": "救出した録画の保存先となる共有フォルダ名を入力してください。初期値は新規作成される共有フォルダ @@PACKAGE@@ です。既存の共有フォルダ名を指定した場合はそのフォルダに保存し、新しい名前の場合はその名前で新規作成します。保存先サブフォルダを指定すると共有フォルダ内のそのフォルダに保存します (空欄なら共有フォルダ直下)。パッケージ用ユーザーへ読み書き権限が付与されます。アンインストールしても共有フォルダと救出済みファイルは削除されません。"
            },
            {
                "type": "textfield",
                "subitems": [
                    {
                        "key": "wizard_share_name",
                        "desc": "保存先共有フォルダ名 (既存名または新規名)",
                        "defaultValue": "@@PACKAGE@@",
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
                "type": "textfield",
                "subitems": [
                    {
                        "key": "wizard_share_subdir",
                        "desc": "保存先サブフォルダ (共有フォルダ内のフォルダ名、空欄可)",
                        "validator": {
                            "allowBlank": true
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
