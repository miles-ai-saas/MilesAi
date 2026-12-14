"""纯文本文件解码（TXT/MD/Markdown），供 loaders 文本分支调用。"""


def parse_text(data: bytes) -> str:
    """依次尝试 utf-8 / gbk，最后 latin-1（可解码任意字节序列，兜底不抛异常）。"""
    for encoding in ("utf-8", "gbk"):
        try:
            return data.decode(encoding)
        except UnicodeDecodeError:
            # 静默可接受：该编码解不出即试下一种，属于预期的编码探测控制流。
            continue
    return data.decode("latin-1")
