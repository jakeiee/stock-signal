"""双模飞书多维表格（Base）适配器。

模式一（本机 Mac 默认）：LarkCliAdapter
  - 严格遵守 lark-base skill 规范：仅调用 `lark-cli base +field-list`、
    `+record-list`（串行、--limit <= 200）、`+record-upsert`，显式传 `--as user`；
    严禁使用 `lark-cli api /open-apis/bitable/v1/...`。
  - 零硬编码用户目录：按 LARK_CLI_BIN -> shutil.which("lark-cli") -> ~/.nvm/versions/node/*/bin/lark-cli 顺序自动发现。
  - 每次执行均在独立 TemporaryDirectory 作为 cwd，防止 +record-list 产生任何临时 ndjson/manifest 污染仓库根目录。

模式二（无头 CI 备选）：OpenApiAdapter
  - 通过 FEISHU_APP_ID + FEISHU_APP_SECRET 换取 tenant_access_token 调用官方 Bitable v1 REST API。
"""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import tempfile
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, List, Mapping, Optional, Protocol, Sequence, Tuple
from zoneinfo import ZoneInfo

import requests

SHANGHAI_TZ = ZoneInfo("Asia/Shanghai")
FEISHU_NUMBER_FIELD_TYPE = 2
FEISHU_MULTI_SELECT_FIELD_TYPE = 4
FEISHU_DATETIME_FIELD_TYPE = 5
FEISHU_URL_FIELD_TYPE = 15
FEISHU_SINGLE_LINK_FIELD_TYPE = 18
FEISHU_DUPLEX_LINK_FIELD_TYPE = 21
FEISHU_LINK_FIELD_TYPES = frozenset({FEISHU_SINGLE_LINK_FIELD_TYPE, FEISHU_DUPLEX_LINK_FIELD_TYPE})
DEFAULT_LINK_FIELD_KEYS = frozenset(
    {
        "来源文章",
        "fldWCqT5yR",
        "关联复盘案例",
        "fldA6eH4qO",
        "关联规则补丁",
        "fldW9NyhO7",
        "相关预测",
        "fldMFVX7rv",
    }
)
DEFAULT_URL_FIELD_KEYS = frozenset(
    {
        "外部原文",
        "fld0jOdiIy",
        "飞书原文",
        "fldguZAdbW",
        "证据链接",
        "fld4slbfCG",
        "数据来源",
        "fldTyp60N5",
    }
)
FEISHU_PERMISSION_ERROR_CODES = frozenset({91403, 99991672, 99991668, 99991663, 1254302})
_MD_LINK_RE = re.compile(r"^\s*\[([^\]]*)\]\((https?://[^)\s]+)\)\s*$", re.IGNORECASE)
_HTTP_URL_RE = re.compile(r"^https?://\S+$", re.IGNORECASE)


def extract_link_record_ids(value: Any) -> List[str]:
    """从单字符串、['recXXX']、[{\"id\": \"recXXX\"}] 或飞书读回对象中提取去重保序的 record_id 列表。"""
    if value is None:
        return []
    raw_items: List[Any]
    if isinstance(value, str):
        raw_items = [value]
    elif isinstance(value, Mapping):
        if isinstance(value.get("link_record_ids"), (list, tuple)):
            raw_items = list(value["link_record_ids"])
        elif isinstance(value.get("record_ids"), (list, tuple)):
            raw_items = list(value["record_ids"])
        else:
            raw_items = [value]
    elif isinstance(value, (list, tuple)):
        raw_items = list(value)
    else:
        raw_items = [value]

    ids: List[str] = []
    seen = set()
    for item in raw_items:
        rid: Optional[str] = None
        if isinstance(item, str):
            rid = item.strip()
        elif isinstance(item, Mapping):
            nested_ids = item.get("link_record_ids")
            if not isinstance(nested_ids, (list, tuple)):
                nested_ids = item.get("record_ids")
            if isinstance(nested_ids, (list, tuple)):
                for sub_id in extract_link_record_ids(nested_ids):
                    if sub_id not in seen:
                        seen.add(sub_id)
                        ids.append(sub_id)
                continue
            cand = item.get("id") or item.get("record_id")
            if cand is not None:
                rid = str(cand).strip()
        elif item is not None:
            rid = str(item).strip()
        if rid and rid not in seen:
            seen.add(rid)
            ids.append(rid)
    return ids


def normalize_link_field_value(value: Any, *, mode: str) -> List[Any]:
    """将双向/单向关联列值归一化为对应适配器要求的写入格式。

    - mode='lark-cli': [{\"id\": \"recXXX\"}, ...]
    - mode='openapi':  [\"recXXX\", ...]
    """
    ids = extract_link_record_ids(value)
    normalized_mode = (mode or "").lower().strip()
    if normalized_mode in {"lark-cli", "lark_cli", "cli"}:
        return [{"id": rid} for rid in ids]
    if normalized_mode in {"openapi", "open_api", "api"}:
        return list(ids)
    raise ValueError(f"不支持的关联列转换模式: {mode!r}")


def _extract_url_and_label(value: Any) -> Tuple[str, str]:
    """从纯 URL 字符串、Markdown `[label](https://...)` 或 `{link, text}` 映射提取 (link, text)。"""
    if value is None:
        return "", ""
    link = ""
    text = ""
    if isinstance(value, Mapping):
        raw_link = value.get("link") or value.get("url") or ""
        raw_text = value.get("text") or ""
        link = str(raw_link).strip()
        text = str(raw_text).strip()
        if not link and text:
            md_m = _MD_LINK_RE.match(text)
            if md_m:
                text = md_m.group(1).strip()
                link = md_m.group(2).strip()
            else:
                link = text
    else:
        raw_str = str(value).strip()
        if not raw_str:
            return "", ""
        md_m = _MD_LINK_RE.match(raw_str)
        if md_m:
            text = md_m.group(1).strip()
            link = md_m.group(2).strip()
        else:
            link = raw_str
            text = raw_str

    if not link:
        return "", ""
    if link.lower().startswith("www."):
        link = f"https://{link}"
    return link, text or link


def normalize_url_field_value(value: Any, *, mode: str) -> Any:
    """将飞书超链接列（type=15 / ui_type=Url）值归一化为对应适配器要求的写入格式。

    - mode='openapi':  {\"link\": \"https://...\", \"text\": \"...\"}（空字符串返回 None）
    - mode='lark-cli': \"https://...\"（空字符串返回 None）
    """
    normalized_mode = (mode or "").lower().strip()
    if normalized_mode not in {"lark-cli", "lark_cli", "cli", "openapi", "open_api", "api"}:
        raise ValueError(f"不支持的超链接列转换模式: {mode!r}")
    if value is None:
        return None
    link, text = _extract_url_and_label(value)
    if not link:
        return None
    if not _HTTP_URL_RE.match(link):
        raise BitableError(f"无法将 URL 字段值 {value!r} 转为合法 http(s) 超链接")
    if normalized_mode in {"openapi", "open_api", "api"}:
        return {"link": link, "text": text or link}
    return link


class BitableError(RuntimeError):
    """飞书多维表格访问异常。"""


class BitableAdapter(Protocol):
    adapter_name: str

    def list_fields(self, base_token: str, table_id: str) -> List[Dict[str, Any]]: ...

    def list_records(
        self,
        base_token: str,
        table_id: str,
        *,
        view_id: Optional[str] = None,
        limit: int = 200,
    ) -> List[Dict[str, Any]]: ...

    def upsert_record(
        self,
        base_token: str,
        table_id: str,
        fields: Mapping[str, Any],
        *,
        record_id: Optional[str] = None,
    ) -> Dict[str, Any]: ...


def discover_lark_cli_cmd(explicit_bin: Optional[str] = None) -> List[str]:
    """自动发现 lark-cli 可执行路径（支持 node + lark-cli 以兼容 macOS launchd 精简 PATH）。"""
    candidates: List[Path] = []
    if explicit_bin:
        candidates.append(Path(explicit_bin))
    env_bin = os.getenv("LARK_CLI_BIN", "").strip()
    if env_bin:
        candidates.append(Path(env_bin))
    which_bin = shutil.which("lark-cli")
    if which_bin:
        candidates.append(Path(which_bin))

    nvm_root = Path.home() / ".nvm" / "versions" / "node"
    if nvm_root.is_dir():
        # 按版本号倒序优先最新 node
        for node_dir in sorted(nvm_root.iterdir(), reverse=True):
            cand = node_dir / "bin" / "lark-cli"
            if cand.exists():
                candidates.append(cand)

    for cand in candidates:
        if cand.exists():
            sibling_node = cand.parent / "node"
            if sibling_node.exists():
                return [str(sibling_node), str(cand)]
            return [str(cand)]

    raise BitableError(
        "未找到 lark-cli。请安装 lark-cli 或设置环境变量 LARK_CLI_BIN，或改用 FEISHU_APP_ID/SECRET OpenAPI 模式。"
    )


def _extract_json_payload(stdout: str) -> Dict[str, Any]:
    text = (stdout or "").strip()
    if not text:
        raise BitableError("lark-cli 返回空输出")
    try:
        return json.loads(text)
    except json.JSONDecodeError:
        start = text.find("{")
        end = text.rfind("}")
        if start >= 0 and end > start:
            try:
                return json.loads(text[start : end + 1])
            except json.JSONDecodeError:
                pass
    raise BitableError(f"无法解析 lark-cli JSON 输出: {text[:300]}")


def _normalize_record_item(raw: Mapping[str, Any]) -> Dict[str, Any]:
    """兼容不同返回结构，统一为 {'record_id': str, 'fields': dict}。"""
    rid = str(raw.get("record_id") or raw.get("id") or "")
    fields = raw.get("fields")
    if not isinstance(fields, dict):
        # 某些扁平输出把字段直接挂在顶层
        fields = {
            k: v
            for k, v in raw.items()
            if k not in {"record_id", "id", "created_time", "last_modified_time", "created_by", "last_modified_by"}
        }
    return {"record_id": rid, "fields": dict(fields)}


def _normalize_field_item(raw: Mapping[str, Any]) -> Dict[str, Any]:
    fid = str(raw.get("field_id") or raw.get("id") or "")
    name = str(raw.get("field_name") or raw.get("name") or "")
    ftype = raw.get("type") or raw.get("ui_type") or ""
    return {
        "field_id": fid,
        "field_name": name,
        "type": ftype,
        "raw": dict(raw),
    }


class LarkCliAdapter:
    """本机 Mac 默认适配器：严格使用 lark-cli base +field-list / +record-list / +record-upsert。"""

    adapter_name = "lark-cli"

    def __init__(
        self,
        *,
        lark_cli_bin: Optional[str] = None,
        identity: str = "user",
        timeout: int = 120,
        runner=subprocess.run,
        link_fields: Optional[Sequence[str]] = None,
    ):
        self._explicit_bin = lark_cli_bin
        self._cmd_prefix: Optional[List[str]] = None
        self.identity = identity
        self.timeout = timeout
        self._runner = runner
        self._extra_link_fields = set(link_fields or ())
        self._link_fields_cache: Dict[Tuple[str, str], set[str]] = {}
        self._url_fields_cache: Dict[Tuple[str, str], set[str]] = {}

    def _prefix(self) -> List[str]:
        if self._cmd_prefix is None:
            self._cmd_prefix = discover_lark_cli_cmd(self._explicit_bin)
        return list(self._cmd_prefix)

    def _build_cmd(self, base_subcommand: str, args: Sequence[str]) -> List[str]:
        if not base_subcommand.startswith("+"):
            raise BitableError(f"禁止调用非 +shortcut 命令: {base_subcommand}")
        return self._prefix() + ["base", base_subcommand, *args, "--as", self.identity]

    def _run_base(self, base_subcommand: str, args: Sequence[str]) -> Tuple[Dict[str, Any], List[Dict[str, Any]]]:
        """在独立临时目录串行执行 lark-cli，防止任何临时 ndjson 文件污染仓库目录。"""
        cmd = self._build_cmd(base_subcommand, args)
        with tempfile.TemporaryDirectory(prefix="decision_ops_lark_") as tmpdir:
            env = dict(os.environ)
            # 若通过 node 执行，把 node 所在目录前置进 PATH，确保子进程/launchd 环境一致
            if len(self._prefix()) >= 1:
                bin_dir = str(Path(self._prefix()[0]).parent)
                env["PATH"] = f"{bin_dir}:{env.get('PATH', '')}"
            proc = self._runner(
                cmd,
                cwd=tmpdir,
                capture_output=True,
                text=True,
                timeout=self.timeout,
                env=env,
            )
            if proc.returncode != 0:
                err_msg = (proc.stderr or proc.stdout or f"exit={proc.returncode}").strip()
                raise BitableError(f"lark-cli base {base_subcommand} 失败: {err_msg[:400]}")
            payload = _extract_json_payload(proc.stdout)
            if payload.get("ok") is False:
                err_obj = payload.get("error") or {}
                raise BitableError(f"lark-cli 返回错误: {err_obj.get('message') or payload}")

            # 若 +record-list 在 tmpdir 生成了 ndjson 导出文件，一并读取（退出 with 自动清理）
            # 实测 lark-cli base +record-list stdout manifest 使用 record_file 键名
            spilled_rows: List[Dict[str, Any]] = []
            data_obj = payload.get("data") if isinstance(payload.get("data"), dict) else payload
            output_file = (
                data_obj.get("record_file")
                or data_obj.get("output_file")
                or data_obj.get("file_path")
            )
            if isinstance(output_file, str) and output_file:
                fpath = Path(output_file)
                if not fpath.is_absolute():
                    fpath = Path(tmpdir) / fpath
                if fpath.is_file():
                    for line in fpath.read_text(encoding="utf-8").splitlines():
                        line = line.strip()
                        if line:
                            spilled_rows.append(json.loads(line))
            return payload, spilled_rows

    def list_fields(self, base_token: str, table_id: str) -> List[Dict[str, Any]]:
        fields: List[Dict[str, Any]] = []
        offset = 0
        limit = 100
        while True:
            payload, _ = self._run_base(
                "+field-list",
                [
                    "--base-token",
                    base_token,
                    "--table-id",
                    table_id,
                    "--offset",
                    str(offset),
                    "--limit",
                    str(limit),
                ],
            )
            data = payload.get("data") if isinstance(payload.get("data"), dict) else payload
            items = data.get("fields") or data.get("items") or []
            for item in items:
                if isinstance(item, Mapping):
                    fields.append(_normalize_field_item(item))
            total = data.get("total")
            has_more = bool(data.get("has_more")) or (
                isinstance(total, int) and offset + len(items) < total and len(items) > 0
            )
            if not has_more or not items:
                break
            offset += len(items)
        link_keys: set[str] = set()
        url_keys: set[str] = set()
        for f in fields:
            raw_type = f.get("type")
            raw_obj = f.get("raw") or {}
            ui_type = raw_obj.get("ui_type")
            if raw_type == "link" or raw_type in FEISHU_LINK_FIELD_TYPES or ui_type in {"SingleLink", "DuplexLink"}:
                if f.get("field_name"):
                    link_keys.add(str(f["field_name"]))
                if f.get("field_id"):
                    link_keys.add(str(f["field_id"]))
            elif raw_type == "url" or raw_type == FEISHU_URL_FIELD_TYPE or ui_type == "Url":
                if f.get("field_name"):
                    url_keys.add(str(f["field_name"]))
                if f.get("field_id"):
                    url_keys.add(str(f["field_id"]))
        self._link_fields_cache[(base_token, table_id)] = link_keys
        self._url_fields_cache[(base_token, table_id)] = url_keys
        return fields

    def list_records(
        self,
        base_token: str,
        table_id: str,
        *,
        view_id: Optional[str] = None,
        limit: int = 200,
    ) -> List[Dict[str, Any]]:
        page_limit = max(1, min(int(limit), 200))  # 严格 <= 200
        records: List[Dict[str, Any]] = []
        offset = 0
        while True:
            args = [
                "--base-token",
                base_token,
                "--table-id",
                table_id,
                "--offset",
                str(offset),
                "--limit",
                str(page_limit),
            ]
            if view_id:
                args.extend(["--view-id", view_id])
            payload, spilled = self._run_base("+record-list", args)
            data = payload.get("data") if isinstance(payload.get("data"), dict) else payload
            raw_items = spilled if spilled else (data.get("records") or data.get("items") or [])
            for item in raw_items:
                if isinstance(item, Mapping):
                    records.append(_normalize_record_item(item))
            if not data.get("has_more") or not raw_items:
                break
            offset += len(raw_items)
        return records

    def _convert_fields_for_write(
        self, base_token: str, table_id: str, fields: Mapping[str, Any]
    ) -> Dict[str, Any]:
        """自动归一化 lark-cli 关联列（[{\"id\": \"recXXX\"}]）与超链接列（纯 URL 字符串）。"""
        known_link_keys = (
            DEFAULT_LINK_FIELD_KEYS
            | self._extra_link_fields
            | self._link_fields_cache.get((base_token, table_id), set())
        )
        known_url_keys = DEFAULT_URL_FIELD_KEYS | self._url_fields_cache.get((base_token, table_id), set())
        converted: Dict[str, Any] = {}
        for k, v in fields.items():
            if v is not None and k in known_link_keys:
                converted[k] = normalize_link_field_value(v, mode="lark-cli")
            elif v is not None and k in known_url_keys:
                converted[k] = normalize_url_field_value(v, mode="lark-cli")
            else:
                converted[k] = v
        return converted

    def upsert_record(
        self,
        base_token: str,
        table_id: str,
        fields: Mapping[str, Any],
        *,
        record_id: Optional[str] = None,
    ) -> Dict[str, Any]:
        payload_fields = self._convert_fields_for_write(base_token, table_id, fields)
        args = [
            "--base-token",
            base_token,
            "--table-id",
            table_id,
            "--json",
            json.dumps(payload_fields, ensure_ascii=False),
        ]
        if record_id:
            args.extend(["--record-id", record_id])
        payload, _ = self._run_base("+record-upsert", args)
        return payload


def _parse_datetime_to_ms(value: Any) -> Any:
    """将 YYYY-MM-DD[ HH:MM[:SS]] 或 ISO-8601 字符串按 Asia/Shanghai 转为 Unix 毫秒整型。"""
    if value is None or isinstance(value, bool):
        return value
    if isinstance(value, int):
        return value
    if isinstance(value, float):
        return int(round(value))
    text = str(value).strip()
    if not text:
        return value
    # 兼容直接传入纯数字时间戳字符串
    if text.isdigit():
        num = int(text)
        return num if num > 10**11 else num * 1000
    iso_candidate = text.replace("Z", "+00:00").replace("/", "-")
    dt: Optional[datetime] = None
    try:
        dt = datetime.fromisoformat(iso_candidate)
    except ValueError:
        for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M", "%Y-%m-%d"):
            try:
                dt = datetime.strptime(iso_candidate, fmt)
                break
            except ValueError:
                continue
    if dt is None:
        raise BitableError(f"无法将 datetime 字段值 {value!r} 转为飞书 OpenAPI Unix 毫秒时间戳")
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=SHANGHAI_TZ)
    return int(round(dt.timestamp() * 1000))


def _format_openapi_error(action: str, body: Optional[Mapping[str, Any]], status_code: int) -> str:
    code = body.get("code") if isinstance(body, Mapping) else None
    msg = body.get("msg") if isinstance(body, Mapping) else None
    base = f"OpenAPI {action} 失败 (HTTP {status_code}, code={code}, msg={msg})"
    if status_code == 403 or code in FEISHU_PERMISSION_ERROR_CODES:
        return (
            f"{base}。排查建议：请确认飞书开放平台应用已开通 `bitable:app` 权限并发布版本，"
            "且已将该飞书应用/机器人添加为目标知识空间与多维表格的「可编辑」协作者。"
        )
    return base


class OpenApiAdapter:
    """无头 CI / GitHub Actions 适配器：走飞书官方 OpenAPI v1 (tenant_access_token)。"""

    adapter_name = "openapi"
    BASE_URL = "https://open.feishu.cn/open-apis"

    def __init__(self, app_id: str, app_secret: str, timeout: int = 30):
        self.app_id = app_id
        self.app_secret = app_secret
        self.timeout = timeout
        self._token: Optional[str] = None
        # 缓存 (base_token, table_id) -> {field_name_or_id: field_type_int}
        self._field_types_cache: Dict[Tuple[str, str], Dict[str, int]] = {}

    def _request_json(
        self,
        method: str,
        url: str,
        action: str,
        *,
        headers: Optional[Mapping[str, str]] = None,
        params: Optional[Mapping[str, Any]] = None,
        json_body: Optional[Mapping[str, Any]] = None,
    ) -> Dict[str, Any]:
        try:
            resp = requests.request(
                method,
                url,
                headers=headers,
                params=params,
                json=json_body,
                timeout=self.timeout,
            )
        except Exception as exc:  # noqa: BLE001
            raise BitableError(f"OpenAPI {action} 网络异常: {type(exc).__name__}: {exc}") from exc

        body: Optional[Dict[str, Any]] = None
        try:
            parsed = resp.json()
            if isinstance(parsed, dict):
                body = parsed
        except Exception:
            body = None

        if resp.status_code >= 400 or (body is not None and body.get("code") != 0):
            raise BitableError(_format_openapi_error(action, body, resp.status_code))
        if body is None:
            raise BitableError(f"OpenAPI {action} 返回非 JSON 响应 (HTTP {resp.status_code}): {resp.text[:200]}")
        return body

    def _get_token(self) -> str:
        if self._token:
            return self._token
        data = self._request_json(
            "POST",
            f"{self.BASE_URL}/auth/v3/tenant_access_token/internal",
            "tenant_access_token",
            json_body={"app_id": self.app_id, "app_secret": self.app_secret},
        )
        token = data.get("tenant_access_token")
        if not token:
            raise BitableError(f"获取 tenant_access_token 失败: {data}")
        self._token = str(token)
        return self._token

    def _headers(self) -> Dict[str, str]:
        return {
            "Authorization": f"Bearer {self._get_token()}",
            "Content-Type": "application/json; charset=utf-8",
        }

    def list_fields(self, base_token: str, table_id: str) -> List[Dict[str, Any]]:
        out: List[Dict[str, Any]] = []
        type_map: Dict[str, int] = {}
        page_token: Optional[str] = None
        while True:
            params: Dict[str, Any] = {"page_size": 100}
            if page_token:
                params["page_token"] = page_token
            body = self._request_json(
                "GET",
                f"{self.BASE_URL}/bitable/v1/apps/{base_token}/tables/{table_id}/fields",
                "list_fields",
                headers=self._headers(),
                params=params,
            )
            data = body.get("data") or {}
            for item in data.get("items") or []:
                norm = _normalize_field_item(item)
                out.append(norm)
                raw_type = item.get("type")
                ui_type = item.get("ui_type")
                if raw_type == FEISHU_DATETIME_FIELD_TYPE or ui_type == "DateTime":
                    ftype = FEISHU_DATETIME_FIELD_TYPE
                elif raw_type == FEISHU_URL_FIELD_TYPE or ui_type == "Url" or raw_type == "url":
                    ftype = FEISHU_URL_FIELD_TYPE
                elif raw_type == FEISHU_SINGLE_LINK_FIELD_TYPE or ui_type == "SingleLink":
                    ftype = FEISHU_SINGLE_LINK_FIELD_TYPE
                elif raw_type == FEISHU_DUPLEX_LINK_FIELD_TYPE or ui_type == "DuplexLink" or raw_type == "link":
                    ftype = FEISHU_DUPLEX_LINK_FIELD_TYPE
                elif raw_type == FEISHU_MULTI_SELECT_FIELD_TYPE or ui_type == "MultiSelect":
                    ftype = FEISHU_MULTI_SELECT_FIELD_TYPE
                elif raw_type == FEISHU_NUMBER_FIELD_TYPE or ui_type == "Number":
                    ftype = FEISHU_NUMBER_FIELD_TYPE
                elif isinstance(raw_type, int):
                    ftype = raw_type
                else:
                    ftype = -1
                if norm["field_name"]:
                    type_map[norm["field_name"]] = ftype
                if norm["field_id"]:
                    type_map[norm["field_id"]] = ftype
            if not data.get("has_more"):
                break
            page_token = data.get("page_token")
        self._field_types_cache[(base_token, table_id)] = type_map
        return out

    def list_records(
        self,
        base_token: str,
        table_id: str,
        *,
        view_id: Optional[str] = None,
        limit: int = 500,
    ) -> List[Dict[str, Any]]:
        out: List[Dict[str, Any]] = []
        page_token: Optional[str] = None
        page_size = max(1, min(int(limit), 500))
        while True:
            params: Dict[str, Any] = {"page_size": page_size}
            if view_id:
                params["view_id"] = view_id
            if page_token:
                params["page_token"] = page_token
            body = self._request_json(
                "GET",
                f"{self.BASE_URL}/bitable/v1/apps/{base_token}/tables/{table_id}/records",
                "list_records",
                headers=self._headers(),
                params=params,
            )
            data = body.get("data") or {}
            for item in data.get("items") or []:
                out.append(_normalize_record_item(item))
            if not data.get("has_more"):
                break
            page_token = data.get("page_token")
        return out

    def _get_field_type_map(self, base_token: str, table_id: str) -> Dict[str, int]:
        key = (base_token, table_id)
        if key not in self._field_types_cache:
            self.list_fields(base_token, table_id)
        return self._field_types_cache.get(key, {})

    def _convert_fields_for_write(
        self, base_token: str, table_id: str, fields: Mapping[str, Any]
    ) -> Dict[str, Any]:
        """按表 Schema 自动转换 OpenAPI v1 字段类型。

        - DateTime (type=5) -> Unix 毫秒整型
        - Url (type=15) -> {\"link\": \"https://...\", \"text\": \"...\"}
        - SingleLink/DuplexLink (type=18/21) -> [\"recXXX\"]
        - MultiSelect (type=4) -> [\"opt1\", ...]
        """
        type_map = self._get_field_type_map(base_token, table_id)
        converted: Dict[str, Any] = {}
        for k, v in fields.items():
            ftype = type_map.get(k)
            if v is not None and ftype == FEISHU_DATETIME_FIELD_TYPE:
                converted[k] = _parse_datetime_to_ms(v)
            elif v is not None and (
                ftype == FEISHU_URL_FIELD_TYPE or (k not in type_map and k in DEFAULT_URL_FIELD_KEYS)
            ):
                converted[k] = normalize_url_field_value(v, mode="openapi")
            elif v is not None and (
                ftype in FEISHU_LINK_FIELD_TYPES or (k not in type_map and k in DEFAULT_LINK_FIELD_KEYS)
            ):
                converted[k] = normalize_link_field_value(v, mode="openapi")
            elif v is not None and ftype == FEISHU_MULTI_SELECT_FIELD_TYPE and isinstance(v, str):
                s = v.strip()
                converted[k] = [s] if s else []
            else:
                converted[k] = v
        return converted

    def upsert_record(
        self,
        base_token: str,
        table_id: str,
        fields: Mapping[str, Any],
        *,
        record_id: Optional[str] = None,
    ) -> Dict[str, Any]:
        payload_fields = self._convert_fields_for_write(base_token, table_id, fields)
        action = "update_record" if record_id else "create_record"
        try:
            if record_id:
                url = f"{self.BASE_URL}/bitable/v1/apps/{base_token}/tables/{table_id}/records/{record_id}"
                return self._request_json(
                    "PUT",
                    url,
                    action,
                    headers=self._headers(),
                    json_body={"fields": payload_fields},
                )
            url = f"{self.BASE_URL}/bitable/v1/apps/{base_token}/tables/{table_id}/records"
            return self._request_json(
                "POST",
                url,
                action,
                headers=self._headers(),
                json_body={"fields": payload_fields},
            )
        except BitableError as exc:
            field_summary = ", ".join(f"{k}:{type(v).__name__}" for k, v in payload_fields.items())
            raise BitableError(
                f"{exc} [table_id={table_id}, record_id={record_id or 'NEW'}, fields=({field_summary})]"
            ) from exc


def create_bitable_adapter(mode: str = "auto", lark_cli_bin: Optional[str] = None) -> BitableAdapter:
    """根据运行模式或环境变量创建飞书多维表格适配器。"""
    m = (mode or "auto").lower().strip()
    app_id = os.getenv("FEISHU_APP_ID", "").strip()
    app_secret = os.getenv("FEISHU_APP_SECRET", "").strip()
    if m == "openapi" or (m == "auto" and app_id and app_secret):
        if not app_id or not app_secret:
            raise BitableError("openapi 模式必须设置 FEISHU_APP_ID 与 FEISHU_APP_SECRET")
        return OpenApiAdapter(app_id=app_id, app_secret=app_secret)
    return LarkCliAdapter(lark_cli_bin=lark_cli_bin)
