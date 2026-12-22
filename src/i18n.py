"""10-language localization module for DocVault backend, CLI, built-in topics, and API responses."""

from __future__ import annotations

import locale as py_locale
import os
import re
from typing import Any

SUPPORTED_LOCALES: tuple[str, ...] = (
    "en",
    "ru",
    "de",
    "es",
    "fr",
    "zh",
    "ja",
    "pt",
    "ko",
    "it",
)

LOCALE_META: dict[str, dict[str, str]] = {
    "en": {"code": "en", "native_name": "English", "english_name": "English", "bcp47": "en-US", "dir": "ltr"},
    "ru": {"code": "ru", "native_name": "Русский", "english_name": "Russian", "bcp47": "ru-RU", "dir": "ltr"},
    "de": {"code": "de", "native_name": "Deutsch", "english_name": "German", "bcp47": "de-DE", "dir": "ltr"},
    "es": {"code": "es", "native_name": "Español", "english_name": "Spanish", "bcp47": "es-ES", "dir": "ltr"},
    "fr": {"code": "fr", "native_name": "Français", "english_name": "French", "bcp47": "fr-FR", "dir": "ltr"},
    "zh": {"code": "zh", "native_name": "简体中文", "english_name": "Chinese (Simplified)", "bcp47": "zh-CN", "dir": "ltr"},
    "ja": {"code": "ja", "native_name": "日本語", "english_name": "Japanese", "bcp47": "ja-JP", "dir": "ltr"},
    "pt": {"code": "pt", "native_name": "Português", "english_name": "Portuguese", "bcp47": "pt-BR", "dir": "ltr"},
    "ko": {"code": "ko", "native_name": "한국어", "english_name": "Korean", "bcp47": "ko-KR", "dir": "ltr"},
    "it": {"code": "it", "native_name": "Italiano", "english_name": "Italian", "bcp47": "it-IT", "dir": "ltr"},
}

BUILTIN_TOPICS_I18N: dict[str, dict[str, str]] = {
    "Договоры": {
        "en": "Contracts",
        "ru": "Договоры",
        "de": "Verträge",
        "es": "Contratos",
        "fr": "Contrats",
        "zh": "合同协议",
        "ja": "契約書",
        "pt": "Contratos",
        "ko": "계약서",
        "it": "Contratti",
    },
    "Финансы": {
        "en": "Finance",
        "ru": "Финансы",
        "de": "Finanzen",
        "es": "Finanzas",
        "fr": "Finances",
        "zh": "财务票据",
        "ja": "財務・経理",
        "pt": "Finanças",
        "ko": "재무·회계",
        "it": "Finanza",
    },
    "Госорганы_и_Справки": {
        "en": "Gov & Certificates",
        "ru": "Госорганы и справки",
        "de": "Behörden & Bescheide",
        "es": "Trámites y Certificados",
        "fr": "Administration & Attestations",
        "zh": "政务与证明",
        "ja": "官公庁・証明書",
        "pt": "Órgãos Públicos e Certidões",
        "ko": "관공서·증명서",
        "it": "Enti Pubblici e Certificati",
    },
    "Техдокументация": {
        "en": "Technical Docs",
        "ru": "Техдокументация",
        "de": "Technik & Handbücher",
        "es": "Documentación Técnica",
        "fr": "Documentation Technique",
        "zh": "技术文档",
        "ja": "技術資料",
        "pt": "Documentação Técnica",
        "ko": "기술 문서",
        "it": "Documentazione Tecnica",
    },
    "Кадры": {
        "en": "HR & Education",
        "ru": "Кадры",
        "de": "Personal & Zeugnisse",
        "es": "RR. HH. y Títulos",
        "fr": "RH & Diplômes",
        "zh": "人事与学历",
        "ja": "人事・資格",
        "pt": "RH e Diplomas",
        "ko": "인사·자격",
        "it": "Risorse Umane e Titoli",
    },
    "Переписка": {
        "en": "Correspondence",
        "ru": "Переписка",
        "de": "Schriftverkehr",
        "es": "Correspondencia",
        "fr": "Correspondance",
        "zh": "往来信函",
        "ja": "書簡・メール",
        "pt": "Correspondência",
        "ko": "서신·이메일",
        "it": "Corrispondenza",
    },
    "Справочники": {
        "en": "References",
        "ru": "Справочники",
        "de": "Nachschlagewerke",
        "es": "Referencias",
        "fr": "Références",
        "zh": "参考手册",
        "ja": "リファレンス",
        "pt": "Referências",
        "ko": "참고 자료",
        "it": "Riferimenti",
    },
    "Без_темы": {
        "en": "Uncategorized",
        "ru": "Без темы",
        "de": "Ohne Thema",
        "es": "Sin categoría",
        "fr": "Sans catégorie",
        "zh": "未分类",
        "ja": "未分類",
        "pt": "Sem categoria",
        "ko": "미분류",
        "it": "Senza categoria",
    },
    "Медицина": {
        "en": "Medical",
        "ru": "Медицина",
        "de": "Medizin",
        "es": "Medicina",
        "fr": "Santé",
        "zh": "医疗健康",
        "ja": "医療",
        "pt": "Saúde",
        "ko": "의료",
        "it": "Medicina",
    },
}

_TOPIC_ALIAS_TO_CANONICAL: dict[str, str] = {}
for _canon, _tr_map in BUILTIN_TOPICS_I18N.items():
    _TOPIC_ALIAS_TO_CANONICAL[_canon.casefold()] = _canon
    _TOPIC_ALIAS_TO_CANONICAL[_canon.replace("_", " ").casefold()] = _canon
    for _label in _tr_map.values():
        _TOPIC_ALIAS_TO_CANONICAL[_label.casefold()] = _canon
        _TOPIC_ALIAS_TO_CANONICAL[re.sub(r"[\s_/·・]+", "_", _label).casefold()] = _canon


def normalize_locale(raw: str | None) -> str:
    """Normalize a locale string (e.g. 'ru-RU.UTF-8', 'zh_Hans', 'en') into SUPPORTED_LOCALES or ''."""
    s = (raw or "").strip().lower()
    if not s or s == "auto":
        return ""
    s = s.split(".")[0].split("@")[0].replace("_", "-")
    primary = s.split("-")[0]
    if primary in SUPPORTED_LOCALES:
        return primary
    return ""


def parse_accept_language(header: str | None) -> str:
    """Select the highest-priority supported locale from an HTTP Accept-Language header."""
    if not header:
        return ""
    candidates: list[tuple[float, str]] = []
    for part in header.split(","):
        piece = part.strip()
        if not piece:
            continue
        lang_tag, *params = [p.strip() for p in piece.split(";")]
        q = 1.0
        for p in params:
            if p.startswith("q="):
                try:
                    q = float(p[2:])
                except ValueError:
                    q = 0.0
        norm = normalize_locale(lang_tag)
        if norm:
            candidates.append((q, norm))
    if not candidates:
        return ""
    candidates.sort(key=lambda item: item[0], reverse=True)
    return candidates[0][1]


def detect_system_locale(default: str = "en") -> str:
    """Detect user OS/environment locale cleanly without failing on non-UTF8 environments."""
    for env_key in ("DOCVAULT_LANG", "LC_ALL", "LC_MESSAGES", "LANG"):
        norm = normalize_locale(os.environ.get(env_key))
        if norm:
            return norm
    try:
        loc, _ = py_locale.getlocale()
        norm = normalize_locale(loc)
        if norm:
            return norm
    except Exception:
        pass
    return default


def resolve_locale(
    preferred: str | None = None,
    *,
    accept_language: str | None = None,
    cfg: Any = None,
    default: str = "en",
) -> str:
    """Resolve effective locale using explicit arg -> Accept-Language -> config -> OS env."""
    for raw in (preferred, parse_accept_language(accept_language)):
        norm = normalize_locale(raw)
        if norm:
            return norm
    if cfg is not None:
        cfg_lang = getattr(cfg, "ui_language", "")
        norm = normalize_locale(cfg_lang)
        if norm:
            return norm
    return detect_system_locale(default=default)


def topic_display_name(topic_path: str, locale: str = "en") -> str:
    """Translate built-in topic segments while keeping custom folder names intact."""
    loc = normalize_locale(locale) or "en"
    raw = str(topic_path or "").strip()
    if not raw:
        return BUILTIN_TOPICS_I18N["Без_темы"].get(loc, "Uncategorized")
    out_parts: list[str] = []
    for seg in raw.split("/"):
        clean = seg.strip()
        if not clean:
            continue
        if clean in BUILTIN_TOPICS_I18N:
            out_parts.append(BUILTIN_TOPICS_I18N[clean].get(loc, BUILTIN_TOPICS_I18N[clean]["en"]))
        else:
            canon = _TOPIC_ALIAS_TO_CANONICAL.get(clean.casefold())
            if canon and canon in BUILTIN_TOPICS_I18N:
                out_parts.append(BUILTIN_TOPICS_I18N[canon].get(loc, clean))
            else:
                out_parts.append(clean)
    return " / ".join(out_parts)


def resolve_builtin_topic_alias(segment: str) -> str:
    """Map any localized label for a built-in category back to its canonical folder key."""
    key = re.sub(r"\s+", " ", (segment or "").strip()).casefold()
    return _TOPIC_ALIAS_TO_CANONICAL.get(key, segment)


TAG_LABELS_I18N: dict[str, dict[str, str]] = {
    "phone": {
        "en": "Phone",
        "ru": "Телефон",
        "de": "Telefon",
        "es": "Teléfono",
        "fr": "Téléphone",
        "zh": "电话",
        "ja": "電話番号",
        "pt": "Telefone",
        "ko": "전화번호",
        "it": "Telefono",
    },
    "inn": {
        "en": "Tax ID (INN)",
        "ru": "ИНН",
        "de": "Steuernummer (INN)",
        "es": "NIF fiscal (INN)",
        "fr": "NIF fiscal (INN)",
        "zh": "纳税人识别号 (INN)",
        "ja": "納税者番号 (INN)",
        "pt": "ID Fiscal (INN)",
        "ko": "납세자 번호 (INN)",
        "it": "ID fiscale (INN)",
    },
    "kpp": {
        "en": "Tax Registration Code (KPP)",
        "ru": "КПП",
        "de": "Steuerregistrierungscode (KPP)",
        "es": "Código de registro fiscal (KPP)",
        "fr": "Code d'enregistrement fiscal (KPP)",
        "zh": "税务登记代码 (KPP)",
        "ja": "税務登録コード (KPP)",
        "pt": "Código de registro fiscal (KPP)",
        "ko": "세무 등록 코드 (KPP)",
        "it": "Codice registrazione fiscale (KPP)",
    },
    "ogrn": {
        "en": "State Reg. Number (OGRN)",
        "ru": "ОГРН/ОГРНИП",
        "de": "Handelsregisternummer (OGRN)",
        "es": "Número de registro estatal (OGRN)",
        "fr": "Numéro d'immatriculation (OGRN)",
        "zh": "国家注册号 (OGRN)",
        "ja": "国家登記番号 (OGRN)",
        "pt": "Número de registro estatal (OGRN)",
        "ko": "국가 등록 번호 (OGRN)",
        "it": "Numero di registro statale (OGRN)",
    },
    "email": {
        "en": "Email",
        "ru": "Email",
        "de": "E-Mail",
        "es": "Correo electrónico",
        "fr": "E-mail",
        "zh": "电子邮箱",
        "ja": "メール",
        "pt": "E-mail",
        "ko": "이메일",
        "it": "Email",
    },
    "date": {
        "en": "Date",
        "ru": "Дата",
        "de": "Datum",
        "es": "Fecha",
        "fr": "Date",
        "zh": "日期",
        "ja": "日付",
        "pt": "Data",
        "ko": "날짜",
        "it": "Data",
    },
    "doc_number": {
        "en": "Document Number",
        "ru": "Номер документа",
        "de": "Dokumentnummer",
        "es": "Número de documento",
        "fr": "Numéro de document",
        "zh": "文档编号",
        "ja": "文書番号",
        "pt": "Número do documento",
        "ko": "문서 번호",
        "it": "Numero documento",
    },
    "money": {
        "en": "Amount",
        "ru": "Сумма",
        "de": "Betrag",
        "es": "Importe",
        "fr": "Montant",
        "zh": "金额",
        "ja": "金額",
        "pt": "Valor",
        "ko": "금액",
        "it": "Importo",
    },
    "iban": {
        "en": "IBAN",
        "ru": "IBAN",
        "de": "IBAN",
        "es": "IBAN",
        "fr": "IBAN",
        "zh": "IBAN 账号",
        "ja": "IBAN",
        "pt": "IBAN",
        "ko": "IBAN",
        "it": "IBAN",
    },
    "case_number": {
        "en": "Case Number",
        "ru": "Номер дела (BG-Nr / Az.)",
        "de": "Aktenzeichen / BG-Nr.",
        "es": "Número de expediente",
        "fr": "Numéro de dossier",
        "zh": "案件编号",
        "ja": "案件番号",
        "pt": "Número do processo",
        "ko": "사건 번호",
        "it": "Numero pratica",
    },
    "tax_id_eu": {
        "en": "EU Tax / VAT ID",
        "ru": "Налоговый ID (Steuer-ID / VAT)",
        "de": "Steuer-ID / USt-IdNr.",
        "es": "NIF / IVA europeo",
        "fr": "Numéro fiscal / TVA UE",
        "zh": "欧盟税号 / VAT",
        "ja": "欧州税務ID / VAT",
        "pt": "NIF / IVA europeu",
        "ko": "유럽 세금 / VAT 번호",
        "it": "Codice fiscale / P.IVA UE",
    },
    "bik": {
        "en": "Bank Code (BIK)",
        "ru": "БИК",
        "de": "Bankleitzahl (BIK)",
        "es": "Código bancario (BIK)",
        "fr": "Code bancaire (BIK)",
        "zh": "银行识别码 (BIK)",
        "ja": "銀行識別コード (BIK)",
        "pt": "Código bancário (BIK)",
        "ko": "은행 식별 코드 (BIK)",
        "it": "Codice bancario (BIK)",
    },
    "bank_account": {
        "en": "Bank Account",
        "ru": "Расчётный / корр. счёт",
        "de": "Bankkonto",
        "es": "Cuenta bancaria",
        "fr": "Compte bancaire",
        "zh": "银行账户",
        "ja": "銀行口座",
        "pt": "Conta bancária",
        "ko": "은행 계좌",
        "it": "Conto bancario",
    },
    "cadastral_number": {
        "en": "Cadastral Number",
        "ru": "Кадастровый номер",
        "de": "Katasternummer",
        "es": "Referencia catastral",
        "fr": "Numéro cadastral",
        "zh": "不动产登记号",
        "ja": "地番・登記番号",
        "pt": "Número cadastral",
        "ko": "지번 / 지적 번호",
        "it": "Identificativo catastale",
    },
    "sku": {
        "en": "Article / SKU",
        "ru": "Артикул / SKU",
        "de": "Artikelnummer / SKU",
        "es": "Artículo / SKU",
        "fr": "Référence / SKU",
        "zh": "货号 / SKU",
        "ja": "品番 / SKU",
        "pt": "Código / SKU",
        "ko": "품목 코드 / SKU",
        "it": "Codice articolo / SKU",
    },
    "counterparty": {
        "en": "Counterparty",
        "ru": "Контрагент",
        "de": "Geschäftspartner",
        "es": "Contraparte",
        "fr": "Contrepartie",
        "zh": "交易方",
        "ja": "取引先",
        "pt": "Contraparte",
        "ko": "거래처",
        "it": "Controparte",
    },
    "vat": {
        "en": "VAT",
        "ru": "НДС",
        "de": "MwSt. / USt.",
        "es": "IVA",
        "fr": "TVA",
        "zh": "增值税",
        "ja": "消費税 / VAT",
        "pt": "IVA / Imposto",
        "ko": "부가가치세",
        "it": "IVA",
    },
    "organization": {
        "en": "Organization",
        "ru": "Организация / ведомство",
        "de": "Organisation / Behörde",
        "es": "Organización / Entidad",
        "fr": "Organisation / Administration",
        "zh": "机构 / 公司",
        "ja": "組織・機関",
        "pt": "Organização / Órgão",
        "ko": "기관 / 회사",
        "it": "Organizzazione / Ente",
    },
    "person": {
        "en": "Person",
        "ru": "Персона / ФИО",
        "de": "Person",
        "es": "Persona",
        "fr": "Personne",
        "zh": "人员 / 姓名",
        "ja": "人物・氏名",
        "pt": "Pessoa",
        "ko": "인물 / 성명",
        "it": "Persona",
    },
    "project": {
        "en": "Project / Topic",
        "ru": "Проект / тема",
        "de": "Projekt / Thema",
        "es": "Proyecto / Tema",
        "fr": "Projet / Sujet",
        "zh": "项目 / 主题",
        "ja": "プロジェクト・案件",
        "pt": "Projeto / Tema",
        "ko": "프로젝트 / 주제",
        "it": "Progetto / Tema",
    },
    "deadline": {
        "en": "Deadline",
        "ru": "Срок / дедлайн",
        "de": "Frist",
        "es": "Fecha límite",
        "fr": "Échéance",
        "zh": "截止日期",
        "ja": "期限",
        "pt": "Prazo",
        "ko": "마감일",
        "it": "Scadenza",
    },
    "doctor": {
        "en": "Doctor / Specialist",
        "ru": "Врач / специалист",
        "de": "Arzt / Facharzt",
        "es": "Médico / Especialista",
        "fr": "Médecin / Spécialiste",
        "zh": "医生 / 专家",
        "ja": "医師・担当医",
        "pt": "Médico / Especialista",
        "ko": "의사 / 전문의",
        "it": "Medico / Specialista",
    },
    "clinic": {
        "en": "Clinic / Practice",
        "ru": "Клиника / праксис",
        "de": "Klinik / Praxis",
        "es": "Clínica / Consulta",
        "fr": "Clinique / Cabinet",
        "zh": "医院 / 诊所",
        "ja": "病院・クリニック",
        "pt": "Clínica / Consultório",
        "ko": "병원 / 의원",
        "it": "Clinica / Studio medico",
    },
    "medication": {
        "en": "Medication / Rx",
        "ru": "Назначение / препарат",
        "de": "Medikament / Rezept",
        "es": "Medicación / Receta",
        "fr": "Médicament / Ordonnance",
        "zh": "用药 / 处方",
        "ja": "処方薬・薬剤",
        "pt": "Medicação / Receita",
        "ko": "처방약 / 약물",
        "it": "Farmaco / Prescrizione",
    },
    "address": {
        "en": "Address",
        "ru": "Адрес",
        "de": "Adresse",
        "es": "Dirección",
        "fr": "Adresse",
        "zh": "地址",
        "ja": "住所",
        "pt": "Endereço",
        "ko": "주소",
        "it": "Indirizzo",
    },
    "insurance_number": {
        "en": "Insurance Policy",
        "ru": "Страховой полис",
        "de": "Versichertennummer",
        "es": "Póliza de seguro",
        "fr": "Numéro d'assurance",
        "zh": "保险单号",
        "ja": "保険証番号",
        "pt": "Apólice de seguro",
        "ko": "보험 번호",
        "it": "Numero polizza / tessera",
    },
}


def tag_display_name(tag_type: str, locale: str = "en", fallback_label: str = "") -> str:
    """Return localized display label for a built-in tag type, falling back cleanly for custom tags."""
    loc = normalize_locale(locale) or "en"
    raw_type = str(tag_type or "").strip()
    key = raw_type.lower()
    tr_map = TAG_LABELS_I18N.get(key)
    if tr_map:
        return tr_map.get(loc) or tr_map.get("en") or fallback_label or raw_type
    fb = str(fallback_label or "").strip()
    return fb or raw_type


MESSAGES: dict[str, dict[str, str]] = {
    "quality_warning": {
        "en": "Analysis, classification, and reasoning are performed by the connected external AI agent via MCP.",
        "ru": "Анализ, классификацию и поиск выполняет внешний AI-агент по MCP.",
        "de": "Analyse, Klassifizierung und Auswertung übernimmt der verbundene externe KI-Agent über MCP.",
        "es": "El análisis, la clasificación y el razonamiento los realiza el agente de IA externo conectado por MCP.",
        "fr": "L'analyse, le classement et le raisonnement sont assurés par l'agent IA externe connecté via MCP.",
        "zh": "文档分析、分类与推理均由已连接的外部 AI 智能体通过 MCP 执行。",
        "ja": "分析・分類・推論は MCP 経由で接続された外部 AI エージェントが実行します。",
        "pt": "A análise, classificação e raciocínio são executados pelo agente de IA externo conectado via MCP.",
        "ko": "분석, 분류 및 추론은 MCP로 연결된 외부 AI 에이전트가 수행합니다.",
        "it": "Analisi, classificazione e ragionamento sono eseguiti dall'agente IA esterno connesso tramite MCP.",
    },
    "mcp_data_notice": {
        "en": "The connected MCP agent can access all unlocked documents. When using a cloud model, MCP responses are sent to that model's provider.",
        "ru": "Подключённый по MCP внешний AI-агент видит все разблокированные документы. При выборе облачной модели данные ответов MCP отправляются её провайдеру.",
        "de": "Der verbundene MCP-Agent sieht alle entsperrten Dokumente. Bei Wahl eines Cloud-Modells werden MCP-Antworten an dessen Anbieter gesendet.",
        "es": "El agente MCP conectado puede ver todos los documentos desbloqueados. Al usar un modelo en la nube, las respuestas MCP se envían a su proveedor.",
        "fr": "L'agent MCP connecté accède à tous les documents déverrouillés. Avec un modèle cloud, les réponses MCP sont transmises à son fournisseur.",
        "zh": "已连接的 MCP 智能体可访问所有已解锁文档。使用云端模型时，MCP 返回的数据将发送至该模型提供商。",
        "ja": "接続された MCP エージェントはロック解除済みの全ドキュメントを参照できます。クラウドモデル使用時は MCP 応答がプロバイダに送信されます。",
        "pt": "O agente MCP conectado vê todos os documentos desbloqueados. Ao usar um modelo em nuvem, as respostas MCP são enviadas ao provedor.",
        "ko": "연결된 MCP 에이전트는 잠금 해제된 모든 문서를 볼 수 있습니다. 클라우드 모델 사용 시 MCP 응답 데이터가 해당 제공업체로 전송됩니다.",
        "it": "L'agente MCP connesso vede tutti i documenti sbloccati. Con un modello cloud, le risposte MCP vengono inviate al relativo provider.",
    },
    "vault_locked_error": {
        "en": "Vault is locked. Enter the master key to unlock.",
        "ru": "Хранилище заблокировано. Введите мастер-ключ.",
        "de": "Tresor ist gesperrt. Bitte Masterschlüssel eingeben.",
        "es": "La bóveda está bloqueada. Introduce la clave maestra.",
        "fr": "Le coffre est verrouillé. Saisissez la clé principale.",
        "zh": "保险库已锁定，请输入主密钥解锁。",
        "ja": "保管庫はロックされています。マスターキーを入力してください。",
        "pt": "O cofre está bloqueado. Digite a chave mestra.",
        "ko": "보관함이 잠겨 있습니다. 마스터 키를 입력하세요.",
        "it": "Il vault è bloccato. Inserisci la chiave principale.",
    },
    "vault_locked_hint": {
        "en": "Unlock the vault in the Web UI or provide HARNESS_MASTER_KEY / OS keyring.",
        "ru": "Разблокируйте хранилище в Web UI или укажите HARNESS_MASTER_KEY / системный keyring.",
        "de": "Entsperren Sie den Tresor in der Web-UI oder über HARNESS_MASTER_KEY / System-Keyring.",
        "es": "Desbloquea la bóveda en la Web UI o proporciona HARNESS_MASTER_KEY / llavero del sistema.",
        "fr": "Déverrouillez le coffre dans l'interface Web ou fournissez HARNESS_MASTER_KEY / trousseau système.",
        "zh": "请在 Web UI 中解锁保险库，或配置 HARNESS_MASTER_KEY / 系统密钥环。",
        "ja": "Web UI で保管庫をロック解除するか、HARNESS_MASTER_KEY / OS キーリングを設定してください。",
        "pt": "Desbloqueie o cofre na Web UI ou forneça HARNESS_MASTER_KEY / chaveiro do sistema.",
        "ko": "Web UI에서 보관함 잠금을 해제하거나 HARNESS_MASTER_KEY / OS 키링을 설정하세요.",
        "it": "Sblocca il vault nella Web UI o imposta HARNESS_MASTER_KEY / portachiavi di sistema.",
    },
    "vault_key_empty": {
        "en": "Master key cannot be empty.",
        "ru": "Мастер-ключ не может быть пустым.",
        "de": "Der Masterschlüssel darf nicht leer sein.",
        "es": "La clave maestra no puede estar vacía.",
        "fr": "La clé principale ne peut pas être vide.",
        "zh": "主密钥不能为空。",
        "ja": "マスターキーは空にできません。",
        "pt": "A chave mestra não pode ficar vazia.",
        "ko": "마스터 키는 비워 둘 수 없습니다.",
        "it": "La chiave principale non può essere vuota.",
    },
    "vault_invalid_key": {
        "en": "Invalid master key or corrupted vault: {error}",
        "ru": "Неверный мастер-ключ или повреждено хранилище: {error}",
        "de": "Ungültiger Masterschlüssel oder beschädigter Tresor: {error}",
        "es": "Clave maestra no válida o bóveda dañada: {error}",
        "fr": "Clé principale invalide ou coffre corrompu : {error}",
        "zh": "主密钥无效或保险库已损坏：{error}",
        "ja": "マスターキーが無効か、保管庫が破損しています: {error}",
        "pt": "Chave mestra inválida ou cofre corrompido: {error}",
        "ko": "마스터 키가 잘못되었거나 보관함이 손상되었습니다: {error}",
        "it": "Chiave principale non valida o vault danneggiato: {error}",
    },
    "vault_encryption_disabled": {
        "en": "Core encryption is disabled (encrypt_vault = false).",
        "ru": "Шифрование ядра отключено (encrypt_vault = false).",
        "de": "Kernverschlüsselung ist deaktiviert (encrypt_vault = false).",
        "es": "El cifrado del núcleo está desactivado (encrypt_vault = false).",
        "fr": "Le chiffrement du noyau est désactivé (encrypt_vault = false).",
        "zh": "核心加密已禁用 (encrypt_vault = false)。",
        "ja": "コア暗号化は無効です (encrypt_vault = false)。",
        "pt": "A criptografia do núcleo está desativada (encrypt_vault = false).",
        "ko": "코어 암호화가 비활성화되어 있습니다 (encrypt_vault = false).",
        "it": "La crittografia del nucleo è disattivata (encrypt_vault = false).",
    },
    "doc_not_found": {
        "en": "Document not found",
        "ru": "Документ не найден",
        "de": "Dokument nicht gefunden",
        "es": "Documento no encontrado",
        "fr": "Document introuvable",
        "zh": "未找到文档",
        "ja": "ドキュメントが見つかりません",
        "pt": "Documento não encontrado",
        "ko": "문서를 찾을 수 없습니다",
        "it": "Documento non trovato",
    },
    "file_not_found_disk": {
        "en": "File not found on disk",
        "ru": "Файл не найден на диске",
        "de": "Datei nicht auf dem Datenträger gefunden",
        "es": "Archivo no encontrado en disco",
        "fr": "Fichier introuvable sur le disque",
        "zh": "磁盘上未找到该文件",
        "ja": "ディスク上にファイルが見つかりません",
        "pt": "Arquivo não encontrado no disco",
        "ko": "디스크에서 파일을 찾을 수 없습니다",
        "it": "File non trovato su disco",
    },
    "unsupported_format": {
        "en": "Unsupported file format: {ext}. Allowed: {allowed}",
        "ru": "Неподдерживаемый формат файла: {ext}. Допустимые форматы: {allowed}",
        "de": "Nicht unterstütztes Dateiformat: {ext}. Zulässig: {allowed}",
        "es": "Formato de archivo no compatible: {ext}. Permitidos: {allowed}",
        "fr": "Format de fichier non pris en charge : {ext}. Autorisés : {allowed}",
        "zh": "不支持的文件格式：{ext}。支持格式：{allowed}",
        "ja": "未対応のファイル形式です: {ext}。対応形式: {allowed}",
        "pt": "Formato de arquivo não suportado: {ext}. Permitidos: {allowed}",
        "ko": "지원하지 않는 파일 형식입니다: {ext}. 지원 형식: {allowed}",
        "it": "Formato file non supportato: {ext}. Formati consentiti: {allowed}",
    },
    "open_native_failed": {
        "en": "Failed to open file in OS: {error}",
        "ru": "Не удалось открыть файл в системе: {error}",
        "de": "Datei konnte nicht im System geöffnet werden: {error}",
        "es": "No se pudo abrir el archivo en el sistema: {error}",
        "fr": "Impossible d'ouvrir le fichier dans le système : {error}",
        "zh": "无法在系统中打开文件：{error}",
        "ja": "OS でファイルを開けませんでした: {error}",
        "pt": "Não foi possível abrir o arquivo no sistema: {error}",
        "ko": "OS에서 파일을 열지 못했습니다: {error}",
        "it": "Impossibile aprire il file nel sistema: {error}",
    },
    "reveal_failed": {
        "en": "Failed to reveal folder in OS: {error}",
        "ru": "Не удалось открыть папку файла: {error}",
        "de": "Ordner konnte nicht geöffnet werden: {error}",
        "es": "No se pudo mostrar la carpeta: {error}",
        "fr": "Impossible d'afficher le dossier : {error}",
        "zh": "无法在文件管理器中定位：{error}",
        "ja": "フォルダーを開けませんでした: {error}",
        "pt": "Não foi possível mostrar a pasta: {error}",
        "ko": "폴더에서 파일을 표시하지 못했습니다: {error}",
        "it": "Impossibile mostrare la cartella: {error}",
    },
    "backup_restore_failed": {
        "en": "Failed to restore backup",
        "ru": "Не удалось восстановить бэкап",
        "de": "Sicherung konnte nicht wiederhergestellt werden",
        "es": "No se pudo restaurar la copia de seguridad",
        "fr": "Échec de la restauration de la sauvegarde",
        "zh": "备份恢复失败",
        "ja": "バックアップの復元に失敗しました",
        "pt": "Falha ao restaurar o backup",
        "ko": "백업 복원에 실패했습니다",
        "it": "Impossibile ripristinare il backup",
    },
    "folder_rename_failed": {
        "en": "Failed to rename folder",
        "ru": "Не удалось переименовать папку",
        "de": "Ordner konnte nicht umbenannt werden",
        "es": "No se pudo renombrar la carpeta",
        "fr": "Impossible de renommer le dossier",
        "zh": "无法重命名文件夹",
        "ja": "フォルダー名を変更できませんでした",
        "pt": "Não foi possível renomear a pasta",
        "ko": "폴더 이름을 변경할 수 없습니다",
        "it": "Impossibile rinominare la cartella",
    },
    "folder_delete_failed": {
        "en": "Failed to delete folder",
        "ru": "Не удалось удалить папку",
        "de": "Ordner konnte nicht gelöscht werden",
        "es": "No se pudo eliminar la carpeta",
        "fr": "Impossible de supprimer le dossier",
        "zh": "无法删除文件夹",
        "ja": "フォルダーを削除できませんでした",
        "pt": "Não foi possível excluir a pasta",
        "ko": "폴더를 삭제할 수 없습니다",
        "it": "Impossibile eliminare la cartella",
    },
    "quarantine_not_found": {
        "en": "Quarantined file not found: {name}",
        "ru": "Файл в карантине не найден: {name}",
        "de": "Datei in Quarantäne nicht gefunden: {name}",
        "es": "Archivo en cuarentena no encontrado: {name}",
        "fr": "Fichier introuvable en quarantaine : {name}",
        "zh": "未找到隔离文件：{name}",
        "ja": "隔離ファイルが見つかりません: {name}",
        "pt": "Arquivo em quarentena não encontrado: {name}",
        "ko": "격리 파일을 찾을 수 없습니다: {name}",
        "it": "File in quarantena non trovato: {name}",
    },
    "bulk_empty_ids": {
        "en": "Select at least one document.",
        "ru": "Выберите хотя бы один документ.",
        "de": "Wählen Sie mindestens ein Dokument aus.",
        "es": "Selecciona al menos un documento.",
        "fr": "Sélectionnez au moins un document.",
        "zh": "请至少选择一个文档。",
        "ja": "少なくとも1つのドキュメントを選択してください。",
        "pt": "Selecione pelo menos um documento.",
        "ko": "문서를 하나 이상 선택하세요.",
        "it": "Seleziona almeno un documento.",
    },
    "bulk_unknown_action": {
        "en": "Unsupported bulk action: {action}",
        "ru": "Неподдерживаемое массовое действие: {action}",
        "de": "Nicht unterstützte Sammelaktion: {action}",
        "es": "Acción masiva no admitida: {action}",
        "fr": "Action groupée non prise en charge : {action}",
        "zh": "不支持的批量操作：{action}",
        "ja": "未対応の一括操作です: {action}",
        "pt": "Ação em massa não suportada: {action}",
        "ko": "지원하지 않는 일괄 작업입니다: {action}",
        "it": "Azione in blocco non supportata: {action}",
    },
    "bulk_topic_required": {
        "en": "Target folder is required for move.",
        "ru": "Для переноса укажите целевую папку.",
        "de": "Für das Verschieben ist ein Zielordner erforderlich.",
        "es": "Se requiere una carpeta de destino para mover.",
        "fr": "Un dossier cible est requis pour déplacer.",
        "zh": "移动操作需要指定目标文件夹。",
        "ja": "移動先のフォルダーを指定してください。",
        "pt": "Informe a pasta de destino para mover.",
        "ko": "이동할 대상 폴더를 지정하세요.",
        "it": "Specifica una cartella di destinazione per lo spostamento.",
    },
    "watched_invalid_path": {
        "en": "Folder does not exist or is not a directory: {path}",
        "ru": "Путь не существует или не является папкой: {path}",
        "de": "Ordner existiert nicht oder ist kein Verzeichnis: {path}",
        "es": "La carpeta no existe o no es un directorio: {path}",
        "fr": "Le dossier n'existe pas ou n'est pas un répertoire : {path}",
        "zh": "路径不存在或不是文件夹：{path}",
        "ja": "フォルダーが存在しないかディレクトリではありません: {path}",
        "pt": "A pasta não existe ou não é um diretório: {path}",
        "ko": "폴더가 존재하지 않거나 디렉터리가 아닙니다: {path}",
        "it": "La cartella non esiste o non è una directory: {path}",
    },
    "watched_forbidden_path": {
        "en": "Cannot watch sensitive system or internal DocVault directories: {path}",
        "ru": "Запрещено подключать системные или внутренние служебные папки DocVault: {path}",
        "de": "System- oder interne DocVault-Ordner dürfen nicht überwacht werden: {path}",
        "es": "No se pueden vigilar directorios del sistema o internos de DocVault: {path}",
        "fr": "Impossible de surveiller des dossiers système ou internes de DocVault : {path}",
        "zh": "禁止监控系统敏感目录或 DocVault 内部目录：{path}",
        "ja": "システムディレクトリや DocVault 内部フォルダーは監視できません: {path}",
        "pt": "Não é permitido monitorar pastas do sistema ou internas do DocVault: {path}",
        "ko": "시스템 또는 DocVault 내부 폴더는 감시할 수 없습니다: {path}",
        "it": "Impossibile monitorare cartelle di sistema o interne di DocVault: {path}",
    },
    "watched_symlink_forbidden": {
        "en": "Symlinked folders are blocked for security.",
        "ru": "Симлинки запрещены политикой безопасности.",
        "de": "Symbolische Links sind aus Sicherheitsgründen blockiert.",
        "es": "Los enlaces simbólicos están bloqueados por seguridad.",
        "fr": "Les liens symboliques sont bloqués pour des raisons de sécurité.",
        "zh": "出于安全考虑禁止使用符号链接文件夹。",
        "ja": "セキュリティのためシンボリックリンクフォルダーは禁止されています。",
        "pt": "Links simbólicos são bloqueados por segurança.",
        "ko": "보안상 심볼릭 링크 폴더는 차단됩니다.",
        "it": "I collegamenti simbolici sono bloccati per sicurezza.",
    },
    "watched_not_found": {
        "en": "Watched folder rule not found",
        "ru": "Правило синхронизации папки не найдено",
        "de": "Überwachter Ordner nicht gefunden",
        "es": "Regla de carpeta vigilada no encontrada",
        "fr": "Dossier surveillé introuvable",
        "zh": "未找到该监控文件夹规则",
        "ja": "監視フォルダーが見つかりません",
        "pt": "Regra de pasta monitorada não encontrada",
        "ko": "감시 폴더 규칙을 찾을 수 없습니다",
        "it": "Cartella monitorata non trovata",
    },
    "reset_invalid_confirm": {
        "en": "Invalid confirmation phrase. Type RESET DOCVAULT.",
        "ru": "Неверная фраза подтверждения. Введите RESET DOCVAULT.",
        "de": "Ungültige Bestätigung. Bitte RESET DOCVAULT eingeben.",
        "es": "Frase de confirmación incorrecta. Escribe RESET DOCVAULT.",
        "fr": "Phrase de confirmation invalide. Saisissez RESET DOCVAULT.",
        "zh": "确认短语无效，请输入 RESET DOCVAULT。",
        "ja": "確認フレーズが正しくありません。RESET DOCVAULT と入力してください。",
        "pt": "Frase de confirmação inválida. Digite RESET DOCVAULT.",
        "ko": "확인 문구가 올바르지 않습니다. RESET DOCVAULT를 입력하세요.",
        "it": "Frase di conferma non valida. Digita RESET DOCVAULT.",
    },
    "updater_up_to_date": {
        "en": "You are running the latest version.",
        "ru": "Установлена актуальная версия.",
        "de": "Die neueste Version ist installiert.",
        "es": "Tienes instalada la última versión.",
        "fr": "Vous disposez de la dernière version.",
        "zh": "当前已是最新版本。",
        "ja": "最新バージョンがインストールされています。",
        "pt": "Você já está na versão mais recente.",
        "ko": "최신 버전이 설치되어 있습니다.",
        "it": "È installata la versione più recente.",
    },
    "updater_not_checked": {
        "en": "Updates have not been checked yet. Run an update check to query GitHub.",
        "ru": "Обновления ещё не проверялись. Запустите проверку, чтобы запросить GitHub.",
        "de": "Updates wurden noch nicht geprüft. Starten Sie eine Prüfung auf GitHub.",
        "es": "Las actualizaciones aún no se han comprobado. Ejecuta una comprobación en GitHub.",
        "fr": "Les mises à jour n'ont pas encore été vérifiées. Lancez une vérification sur GitHub.",
        "zh": "尚未检查更新，请运行更新检查以查询 GitHub。",
        "ja": "更新はまだ確認されていません。更新チェックを実行して GitHub を確認してください。",
        "pt": "As atualizações ainda não foram verificadas. Execute uma verificação no GitHub.",
        "ko": "업데이트를 아직 확인하지 않았습니다. 업데이트 확인을 실행해 GitHub를 조회하세요.",
        "it": "Gli aggiornamenti non sono ancora stati verificati. Avvia un controllo su GitHub.",
    },
    "updater_available": {
        "en": "Update available.",
        "ru": "Доступно обновление.",
        "de": "Update verfügbar.",
        "es": "Actualización disponible.",
        "fr": "Mise à jour disponible.",
        "zh": "发现可用更新。",
        "ja": "アップデートが利用可能です。",
        "pt": "Atualização disponível.",
        "ko": "업데이트가 있습니다.",
        "it": "Aggiornamento disponibile.",
    },
    "updater_disabled": {
        "en": "Running without .git and without server.github_repo in config.toml — auto-update disabled.",
        "ru": "Запущено без .git и без server.github_repo в config.toml — автообновление отключено.",
        "de": "Läuft ohne .git und server.github_repo in config.toml — Auto-Update deaktiviert.",
        "es": "Ejecución sin .git ni server.github_repo en config.toml — actualización automática desactivada.",
        "fr": "Exécution sans .git ni server.github_repo dans config.toml — mise à jour auto désactivée.",
        "zh": "当前无 .git 且未配置 server.github_repo — 自动更新已禁用。",
        "ja": ".git および server.github_repo が未設定のため自動更新は無効です。",
        "pt": "Executando sem .git e sem server.github_repo no config.toml — atualização automática desativada.",
        "ko": ".git 및 server.github_repo 설정이 없어 자동 업데이트가 비활성화되었습니다.",
        "it": "In esecuzione senza .git e senza server.github_repo in config.toml — aggiornamento automatico disattivato.",
    },
    "updater_dirty": {
        "en": "Tracked files contain local modifications. Commit or stash them before updating.",
        "ru": "Обнаружены локальные изменения в отслеживаемых файлах git. Сохраните или откатите их перед обновлением.",
        "de": "Lokale Änderungen an verfolgten Dateien gefunden. Bitte vor dem Update sichern oder verwerfen.",
        "es": "Hay cambios locales en archivos rastreados. Haz commit o stash antes de actualizar.",
        "fr": "Modifications locales détectées sur des fichiers suivis. Validez ou remisez avant la mise à jour.",
        "zh": "检测到已跟踪文件有本地修改，请先提交或暂存后再更新。",
        "ja": "追跡対象ファイルにローカル変更があります。更新前に commit または stash してください。",
        "pt": "Há alterações locais em arquivos rastreados. Faça commit ou stash antes de atualizar.",
        "ko": "추적된 파일에 로컬 변경 사항이 있습니다. 업데이트 전에 커밋하거나 스태시하세요.",
        "it": "Rilevate modifiche locali ai file tracciati. Esegui commit o stash prima di aggiornare.",
    },
    "cli_setup_done": {
        "en": "DocVault setup completed successfully.",
        "ru": "Настройка DocVault завершена успешно.",
        "de": "DocVault-Einrichtung erfolgreich abgeschlossen.",
        "es": "La configuración de DocVault se completó con éxito.",
        "fr": "Configuration de DocVault terminée avec succès.",
        "zh": "DocVault 初始化设置已完成。",
        "ja": "DocVault のセットアップが完了しました。",
        "pt": "Configuração do DocVault concluída com sucesso.",
        "ko": "DocVault 설정이 완료되었습니다.",
        "it": "Configurazione di DocVault completata con successo.",
    },
    "cli_starting_server": {
        "en": "Starting DocVault launcher at {url} (Inbox watch active)",
        "ru": "Запуск DocVault на {url} (наблюдение Inbox активно)",
        "de": "Starte DocVault auf {url} (Inbox-Überwachung aktiv)",
        "es": "Iniciando DocVault en {url} (vigilancia de Inbox activa)",
        "fr": "Démarrage de DocVault sur {url} (surveillance Inbox active)",
        "zh": "正在启动 DocVault：{url}（收件箱监控已开启）",
        "ja": "DocVault を起動しています: {url}（受信トレイ監視中）",
        "pt": "Iniciando DocVault em {url} (monitoramento Inbox ativo)",
        "ko": "DocVault 시작 중: {url} (Inbox 감시 활성)",
        "it": "Avvio di DocVault su {url} (monitoraggio Inbox attivo)",
    },
    "inbox_guide_text": {
        "en": (
            "HOW TO USE INBOX_DROP_HERE\n"
            "===========================\n\n"
            "1. Drop files directly into this folder — DocVault parses PDF/Office/EML/ZIP,\n"
            "   extracts text, tables, and entities, and auto-sorts by topic.\n"
            "2. To force a folder or subfolder, place files inside a matching subfolder\n"
            "   (e.g. Contracts/, Finance/Taxes/, Medical/Labs/).\n"
            "3. Sorted files in data/archive/ and originals in data/originals/ remain readable,\n"
            "   while SQLite, parsed markdown, and graph bundles are encrypted with AES-256-GCM.\n"
            "4. Corrupted or password-protected files go to data/quarantine/.\n"
        ),
        "ru": (
            "КАК ПОЛЬЗОВАТЬСЯ ПАПКОЙ ИМПОРТА (INBOX_DROP_HERE)\n"
            "=====================================================\n\n"
            "1. Бросьте файл прямо в корень этой папки — DocVault сам разберёт PDF/Office/EML/ZIP,\n"
            "   распознает текст/таблицы, извлечёт реквизиты и автоматически отсортирует в тему.\n"
            "2. Если нужно задать папку или подпапку принудительно — положите файл в нужную директорию\n"
            "   (например: Договоры/, Финансы/Налоги/, Медицина/Анализы/).\n"
            "3. Оригиналы и рассортированные копии в data/archive/ и data/originals/ остаются открытыми,\n"
            "   а БД, индексы, распарсенный текст и граф в data/db/, data/parsed/, data/obsidian_vault/ шифруются.\n"
            "4. Битые/запароленные файлы попадают в data/quarantine/, дубликаты — в data/archive/_duplicates/.\n"
        ),
        "de": (
            "SO NUTZEN SIE INBOX_DROP_HERE\n"
            "=============================\n\n"
            "1. Legen Sie Dateien direkt in diesen Ordner — DocVault analysiert PDF/Office/EML/ZIP,\n"
            "   extrahiert Text, Tabellen und Entitäten und sortiert automatisch.\n"
            "2. Für feste Zielordner legen Sie Dateien in Unterordner\n"
            "   (z. B. Verträge/, Finanzen/Steuern/, Medizin/Befunde/).\n"
            "3. Dateien in data/archive/ und data/originals/ bleiben regulär lesbar;\n"
            "   SQLite-Index, Markdown und Graph sind mit AES-256-GCM verschlüsselt.\n"
            "4. Defekte oder passwortgeschützte Dateien landen in data/quarantine/.\n"
        ),
        "es": (
            "CÓMO USAR INBOX_DROP_HERE\n"
            "=========================\n\n"
            "1. Suelta archivos aquí — DocVault procesa PDF/Office/EML/ZIP,\n"
            "   extrae texto, tablas y entidades, y los clasifica automáticamente.\n"
            "2. Para fijar carpeta o subcarpeta, coloca el archivo dentro de esa subcarpeta.\n"
            "3. data/archive/ y data/originals/ permanecen legibles; la base y el grafo usan AES-256-GCM.\n"
            "4. Archivos dañados o con contraseña van a data/quarantine/.\n"
        ),
        "fr": (
            "UTILISER INBOX_DROP_HERE\n"
            "========================\n\n"
            "1. Déposez vos fichiers ici — DocVault analyse PDF/Office/EML/ZIP,\n"
            "   extrait texte, tableaux et entités et classe automatiquement.\n"
            "2. Pour forcer un dossier ou sous-dossier, déposez le fichier dedans.\n"
            "3. data/archive/ et data/originals/ restent lisibles ; l'index et le graphe sont chiffrés en AES-256-GCM.\n"
            "4. Les fichiers chiffrés par mot de passe ou corrompus vont dans data/quarantine/.\n"
        ),
        "zh": (
            "INBOX_DROP_HERE 使用说明\n"
            "========================\n\n"
            "1. 将文件直接拖入此文件夹，DocVault 会自动解析 PDF/Office/EML/ZIP 并提取文本、表格与实体。\n"
            "2. 若需指定目标文件夹或子文件夹，请将文件放入对应子目录中。\n"
            "3. data/archive/ 与 data/originals/ 中的文件保持明文可读；数据库、解析文本与知识图谱采用 AES-256-GCM 加密。\n"
            "4. 损坏或加密的文档会移入 data/quarantine/。\n"
        ),
        "ja": (
            "INBOX_DROP_HERE の使い方\n"
            "========================\n\n"
            "1. ここにファイルを置くと PDF/Office/EML/ZIP を自動解析し、本文・表・固有表現を抽出して分類します。\n"
            "2. 特定のフォルダーに入れたい場合はサブフォルダーに配置してください。\n"
            "3. data/archive/ と data/originals/ はそのまま開け、DB・解析文・グラフは AES-256-GCM で暗号化されます。\n"
            "4. 破損やパスワード付きファイルは data/quarantine/ に移動されます。\n"
        ),
        "pt": (
            "COMO USAR INBOX_DROP_HERE\n"
            "=========================\n\n"
            "1. Solte arquivos nesta pasta — o DocVault analisa PDF/Office/EML/ZIP e classifica automaticamente.\n"
            "2. Para escolher pasta ou subpasta específica, coloque o arquivo na subpasta desejada.\n"
            "3. data/archive/ e data/originals/ ficam acessíveis; banco, textos e grafo usam AES-256-GCM.\n"
            "4. Arquivos corrompidos ou com senha vão para data/quarantine/.\n"
        ),
        "ko": (
            "INBOX_DROP_HERE 사용 안내\n"
            "=========================\n\n"
            "1. 이 폴더에 파일을 넣으면 DocVault가 PDF/Office/EML/ZIP을 분석해 텍스트·표·개체를 추출하고 자동 분류합니다.\n"
            "2. 원하는 폴더에 바로 넣으려면 해당 하위 폴더에 파일을 두세요.\n"
            "3. data/archive/ 및 data/originals/ 파일은 그대로 열리며, DB·파싱·그래프는 AES-256-GCM으로 암호화됩니다.\n"
            "4. 손상되거나 암호화된 파일은 data/quarantine/로 이동합니다.\n"
        ),
        "it": (
            "COME USARE INBOX_DROP_HERE\n"
            "==========================\n\n"
            "1. Trascina i file qui — DocVault analizza PDF/Office/EML/ZIP, estrae testo/tabelle ed entità e li ordina.\n"
            "2. Per forzare una cartella o sottocartella, sposta il file nella sottocartella desiderata.\n"
            "3. data/archive/ e data/originals/ restano accessibili; database e grafo sono cifrati con AES-256-GCM.\n"
            "4. I file danneggiati o protetti da password vengono spostati in data/quarantine/.\n"
        ),
    },
    "trash_empty": {
        "en": "Trash is empty.",
        "ru": "Корзина пуста.",
        "de": "Der Papierkorb ist leer.",
        "es": "La papelera está vacía.",
        "fr": "La corbeille est vide.",
        "zh": "回收站为空。",
        "ja": "ゴミ箱は空です。",
        "pt": "A lixeira está vazia.",
        "ko": "휴지통이 비어 있습니다.",
        "it": "Il cestino è vuoto.",
    },
    "mobile_session_expired": {
        "en": "Mobile upload session expired.",
        "ru": "Сессия мобильной загрузки истекла.",
        "de": "Die mobile Upload-Sitzung ist abgelaufen.",
        "es": "La sesión de carga móvil ha expirado.",
        "fr": "La session d'import mobile a expiré.",
        "zh": "手机上传会话已过期。",
        "ja": "モバイル送信セッションの有効期限が切れました。",
        "pt": "A sessão de envio móvel expirou.",
        "ko": "모바일 업로드 세션이 만료되었습니다.",
        "it": "La sessione di caricamento mobile è scaduta.",
    },
    "imap_sync_done": {
        "en": "IMAP synced: {count} new document(s).",
        "ru": "IMAP синхронизирован: {count} новых документов.",
        "de": "IMAP synchronisiert: {count} neue(s) Dokument(e).",
        "es": "IMAP sincronizado: {count} documento(s) nuevo(s).",
        "fr": "IMAP synchronisé : {count} nouveau(x) document(s).",
        "zh": "IMAP 已同步：新增 {count} 份文档。",
        "ja": "IMAP 同期完了: {count} 件の新規ドキュメント。",
        "pt": "IMAP sincronizado: {count} novo(s) documento(s).",
        "ko": "IMAP 동기화 완료: 새 문서 {count}건.",
        "it": "IMAP sincronizzato: {count} nuovo/i documento/i.",
    },
    "dossier_compiled": {
        "en": "Dossier compiled: {title}",
        "ru": "Досье собрано: {title}",
        "de": "Dossier erstellt: {title}",
        "es": "Dossier compilado: {title}",
        "fr": "Dossier compilé : {title}",
        "zh": "档案汇编已生成：{title}",
        "ja": "ドシエを作成しました: {title}",
        "pt": "Dossiê compilado: {title}",
        "ko": "도시에 생성 완료: {title}",
        "it": "Dossier compilato: {title}",
    },
    "lint_clean": {
        "en": "Archive consistency check passed with no findings.",
        "ru": "Проверка целостности архива пройдена без ошибок.",
        "de": "Archiv-Konsistenzprüfung ohne Befunde abgeschlossen.",
        "es": "La verificación de consistencia finalizó sin problemas.",
        "fr": "Contrôle de cohérence terminé sans anomalie.",
        "zh": "归档一致性检查通过，未发现问题。",
        "ja": "アーカイブ整合性チェックは問題なく完了しました。",
        "pt": "Verificação de consistência concluída sem problemas.",
        "ko": "보관함 일관성 점검이 문제없이 완료되었습니다.",
        "it": "Controllo di coerenza completato senza anomalie.",
    },
    "pdf_rotated": {
        "en": "PDF pages rotated.",
        "ru": "Страницы PDF повёрнуты.",
        "de": "PDF-Seiten gedreht.",
        "es": "Páginas PDF rotadas.",
        "fr": "Pages PDF pivotées.",
        "zh": "PDF 页面已旋转。",
        "ja": "PDF ページを回転しました。",
        "pt": "Páginas do PDF giradas.",
        "ko": "PDF 페이지를 회전했습니다.",
        "it": "Pagine PDF ruotate.",
    },
    "pdf_split_done": {
        "en": "PDF split into {count} document(s).",
        "ru": "PDF разделён на {count} документ(ов).",
        "de": "PDF in {count} Dokument(e) geteilt.",
        "es": "PDF dividido en {count} documento(s).",
        "fr": "PDF divisé en {count} document(s).",
        "zh": "PDF 已拆分为 {count} 份文档。",
        "ja": "PDF を {count} 件のドキュメントに分割しました。",
        "pt": "PDF dividido em {count} documento(s).",
        "ko": "PDF를 {count}개 문서로 분할했습니다.",
        "it": "PDF diviso in {count} documento/i.",
    },
    "pdf_searchable_done": {
        "en": "Searchable text layer applied.",
        "ru": "Текстовый слой для поиска добавлен.",
        "de": "Durchsuchbare Textebene hinzugefügt.",
        "es": "Capa de texto buscable aplicada.",
        "fr": "Couche texte consultable appliquée.",
        "zh": "已应用可搜索文本层。",
        "ja": "検索可能なテキスト層を適用しました。",
        "pt": "Camada de texto pesquisável aplicada.",
        "ko": "검색 가능한 텍스트 레이어가 적용되었습니다.",
        "it": "Livello di testo ricercabile applicato.",
    },
}


def t(key: str, locale: str = "en", **kwargs: Any) -> str:
    """Lookup localized backend/CLI string cleanly with parameter interpolation."""
    loc = normalize_locale(locale) or "en"
    entry = MESSAGES.get(key)
    if not entry:
        return key
    tpl = entry.get(loc) or entry.get("en") or key
    if not kwargs:
        return tpl
    try:
        return tpl.format(**kwargs)
    except Exception:
        return tpl


def list_supported_locales() -> list[dict[str, str]]:
    """Return ordered metadata for all 10 supported locales."""
    return [LOCALE_META[code] for code in SUPPORTED_LOCALES]
