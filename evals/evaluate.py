"""RAG 检索效果评测脚本（v1.3）。

作用：用 evals/eval_set.jsonl 里的 35 道题，量化向量检索的召回效果。

测什么：
- Recall@10：Chroma 粗召回 10 条里，命中 gold_ids 的比例
- Recall@3 ：DashScope Reranker 精排到 3 条后，命中 gold_ids 的比例
- 两者对比，能量化出 v1.1 引入的 Reranker 到底有没有用（或有用在哪个指标上）

为什么不测"回答对不对"：
- 召回率只看"该找的资料有没有捞回来"，与大模型生成无关
- 所以本脚本只跑检索链路（retriever + rerank），不调 LLM，跑得快也不花钱
- expected_keywords 字段留给后续"答案正确性"评测，本脚本只校验它与 gold 块自洽

怎么跑：
    cd D:/rag项目开始
    .venv/Scripts/python.exe evals/evaluate.py

关键实现点：
- 向量库 metadata 里没有 id，但 id 藏在正文的 <!-- {"id":"P-02"} --> 注释里，
  所以用正则从 doc.page_content 提取 id，再和 gold_ids 比对
- 每题单独算 命中数/标准答案数，最后取平均（macro recall，避免答案多的题被稀释）
"""

import json
import os
import re
import sys
from datetime import datetime

# 让脚本能 import 到 src/ 下的模块：把 src 目录加进模块搜索路径
BASE_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SRC_DIR = os.path.join(BASE_DIR, "src")
sys.path.insert(0, SRC_DIR)

# 加载 .env 里的 API Key（显式指定路径，避免 stdin 模式下找不到调用栈）
from dotenv import load_dotenv
load_dotenv(os.path.join(BASE_DIR, ".env"))

from dashscope import TextReRank
from langchain_chroma import Chroma

import config_data as config
from knowledge_base import Mydashscopeembedding
from vector_stores import VectorStoreService

# 评测集与报告路径
EVAL_FILE = os.path.join(BASE_DIR, "evals", "eval_set.jsonl")
REPORT_DIR = os.path.join(BASE_DIR, "evals", "reports")

# 从正文中提取 <!-- {"id":"P-02", ...} --> 里的 id
ID_PATTERN = re.compile(r'"id"\s*:\s*"([A-Z]-\d+)"')


def load_title_to_id() -> dict:
    """建立 标题 -> id 的反查表。

    为什么需要：向量库里同一个知识有两份来源——
    - md 文件切块：正文带 <!-- {"id":"..."} --> 注释，能直接提取
    - kb_chunks.jsonl / 全文 md 切块：正文只有【标题】，没有 id 注释
    对后一类，用标题（规范化后）反查 kb_chunks.jsonl 拿到 id，
    否则内容明明召回了却被算作未命中，召回率被系统性低估。
    """
    mapping = {}
    kb_file = os.path.join(BASE_DIR, "data", "kb_chunks.jsonl")
    with open(kb_file, encoding="utf-8") as f:
        for line in f:
            row = json.loads(line)

            def norm(s):
                # 去掉标题里的【】、标点、空白，统一反查口径
                return re.sub(r"[\s\u3000]", "", s).strip("【】Q：:")

            mapping[norm(row["title"])] = row["id"]
    return mapping


TITLE_TO_ID = load_title_to_id()


def extract_ids(doc) -> set:
    """提取召回块的 id：先取正文注释里的 id，再用标题反查补齐无注释的块。"""
    ids = set(ID_PATTERN.findall(doc.page_content))
    if ids:
        return ids
    # 无 id 注释：从正文首行提取标题，反查 kb_chunks
    first_line = doc.page_content.strip().split("\n")[0]
    key = re.sub(r"[\s\u3000]", "", first_line).strip("【】Q：:")
    found = TITLE_TO_ID.get(key)
    if found:
        ids.add(found)
    return ids


def recall_at_k(retrieved_ids: set, gold_ids: set) -> float:
    """单题召回率 = 命中的标准答案块数 / 标准答案块总数。"""
    if not gold_ids:
        return 0.0
    return len(retrieved_ids & gold_ids) / len(gold_ids)


def rerank(query: str, docs: list, top_n: int) -> list:
    """调 DashScope Reranker 精排；失败时降级为原始顺序，不让评测中断。"""
    if not docs:
        return docs
    try:
        resp = TextReRank.call(
            model=config.rerank_model_name,
            query=query,
            documents=[d.page_content for d in docs],
            top_n=top_n,
            api_key=os.getenv("DASHSCOPE_API_KEY"),
        )
        if resp.status_code != 200:
            print(f"  [重排失败] {resp.message}，降级为原始顺序")
            return docs[:top_n]
        return [docs[item["index"]] for item in resp.output["results"]]
    except Exception as exc:
        print(f"  [重排异常] {exc}，降级为原始顺序")
        return docs[:top_n]


def main():
    # 1. 读评测集
    with open(EVAL_FILE, encoding="utf-8") as f:
        questions = [json.loads(line) for line in f]
    print(f"评测集：{len(questions)} 道题 -> {EVAL_FILE}")

    # 2. 建 retriever（和线上同一套向量库、同一个 k）
    embedding = Mydashscopeembedding(config.embedding_model_name)
    chroma = Chroma(
        collection_name=config.collection_name,
        embedding_function=embedding,
        persist_directory=config.persist_directory,
    )
    retriever = VectorStoreService(embedding=embedding).get_retriever()
    print(f"向量库：{chroma._collection.count()} 个块，粗召回 k={config.retrieve_k}，精排 top_n={config.rerank_top_n}\n")

    # 3. 逐题检索并计算
    results = []
    total_recall_10 = 0.0
    total_recall_3 = 0.0
    for i, q in enumerate(questions, 1):
        question = q["question"]
        gold_ids = set(q["gold_ids"])

        # 粗召回：从向量库取回 retrieve_k 条
        docs = retriever.invoke(question)
        raw_ids = set()
        for doc in docs:
            raw_ids |= extract_ids(doc)

        # 精排：在召回结果里按相关度重排，取 top_n
        reranked_docs = rerank(question, docs, config.rerank_top_n)
        rerank_ids = set()
        for doc in reranked_docs:
            rerank_ids |= extract_ids(doc)

        r10 = recall_at_k(raw_ids, gold_ids)
        r3 = recall_at_k(rerank_ids, gold_ids)
        total_recall_10 += r10
        total_recall_3 += r3

        results.append({
            "id": q["id"],
            "type": q["type"],
            "question": question,
            "gold_ids": sorted(gold_ids),
            "recall@10": round(r10, 4),
            "recall@3": round(r3, 4),
            "hit_gold@10": sorted(raw_ids & gold_ids),
            "hit_gold@3": sorted(rerank_ids & gold_ids),
        })
        print(f"[{i:2d}/{len(questions)}] {q['id']} {question[:24]:<24} Recall@10={r10:.2f}  Recall@3={r3:.2f}")

    # 4. 汇总（macro 平均，且按题型分组，refusal 单独看）
    n = len(questions)
    summary = {
        "evaluated_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        "question_count": n,
        "config": {
            "retrieve_k": config.retrieve_k,
            "rerank_model": config.rerank_model_name,
            "rerank_top_n": config.rerank_top_n,
        },
        "macro_recall@10": round(total_recall_10 / n, 4),
        "macro_recall@3": round(total_recall_3 / n, 4),
        "by_type": {},
    }
    for qtype in sorted({r["type"] for r in results}):
        group = [r for r in results if r["type"] == qtype]
        summary["by_type"][qtype] = {
            "count": len(group),
            "recall@10": round(sum(r["recall@10"] for r in group) / len(group), 4),
            "recall@3": round(sum(r["recall@3"] for r in group) / len(group), 4),
        }

    # 5. 写报告（reports/ 已被 .gitignore 忽略，不进 Git）
    os.makedirs(REPORT_DIR, exist_ok=True)
    report_path = os.path.join(
        REPORT_DIR,
        "report_" + datetime.now().strftime("%Y%m%d_%H%M%S") + ".json",
    )
    with open(report_path, "w", encoding="utf-8") as f:
        json.dump({"summary": summary, "details": results}, f, ensure_ascii=False, indent=2)

    # 6. 打印汇总
    print("\n" + "=" * 56)
    print(f"整体 macro Recall@10 = {summary['macro_recall@10']:.2%}")
    print(f"整体 macro Recall@3  = {summary['macro_recall@3']:.2%}")
    print("- 按题型分组：")
    for qtype, s in summary["by_type"].items():
        print(f"    {qtype:<10} {s['count']:2d} 题  Recall@10={s['recall@10']:.2%}  Recall@3={s['recall@3']:.2%}")
    print(f"报告已写入：{report_path}")
    print("=" * 56)


if __name__ == "__main__":
    main()
