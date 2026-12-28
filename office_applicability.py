"""Version 1 filing labels, derived only from the immutable, attested employee note.

Never use a file's name, its contents, a subsequent comment or a model message
as evidence of the employee's intent. These labels are not ACLs or approval.
"""
import re


_PRK = "(?:甲公司|PRK)"
_JB = "(?:乙公司|JB)"
_JOIN = "(?:和|及|与|、|/|跟)"
_BOTH = f"(?:{_PRK}{_JOIN}{_JB}|{_JB}{_JOIN}{_PRK}|两家公司|两公司|两边|两家|双公司)"
_HINT = re.compile(
    rf"(?:适用于|供|给)?(?:({_BOTH})|({_PRK})|({_JB}))"
    r"(?:均可|都可|均|都|共同)?(?:适用|共用|通用|用|使用|共享|专用)?(?:的)?", re.I)
_UNCERTAIN = re.compile(
    r"否|不|未|等一下|疑|先别|或|暂缓|取消|不要|[？?「」“”\"<>:：‘’\n\r]|如果|假如|可否|能否|可能|示例|错|不要|只限|待确认|仅限|另外|之外|除外|代为|据说|参考|比如|请问|是否|吗|待核")


def applies(note):
    if not isinstance(note, str) or len(note) > 280:
        return []
    text = re.sub("[ \u3000]+", "", note)
    if ("权威" not in text or _UNCERTAIN.search(text) or
            not re.search(r"整理|暂存|放入|收录|上传|提交|上交|保存|归档|收集|入库|归集", text)):
        return []
    matches = list(_HINT.finditer(text))
    if len(matches) != 1:
        return []
    hit = matches[0]
    left, right = text[:hit.start()], text[hit.end():]
    if left and not re.search(r"[，,。]$", left):
        if not (
            re.search(r"(?:是|这|这些|该|这批|份|批|个|把|将|按|作为|给|请)$", left)
            and re.match("权威|文件|文档|附件|资料|材料|原件|表格|制度|版本", right)
        ) and not (
            re.search(r"(?:文件夹|文件|文档|附件|资料|材料|原件|表格|制度|版本)$", left)
            and re.match(r"[，,。]", right)
        ):
            return []
    return ["PRK", "JB"] if hit[1] else ["PRK"] if hit[2] else ["JB"]


def evidence(batch, pin, labels):
    return batch + "/" + pin + "/" + "+".join(labels)
