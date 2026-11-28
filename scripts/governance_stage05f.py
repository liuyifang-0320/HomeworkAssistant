"""仅本轮冻结合成副本的只读数据盘点；不支持 --apply 或物理删除。"""
import argparse
import json
from pathlib import Path
import sqlite3
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'backend'))
from app.data_governance import inventory, seal_snapshot
from app.storage import has_reparse_component


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('action', choices=('seal', 'inventory'))
    parser.add_argument('--root', type=Path)
    parser.add_argument('--workspace-id')
    parser.add_argument('--stopped', action='store_true')
    parser.add_argument('--subject', choices=('administrator', 'student'), default='administrator')
    parser.add_argument('--student-id')
    parser.add_argument('--output', type=Path, required=True)
    args = parser.parse_args(argv)
    try:
        if args.root is not None and args.output.resolve().is_relative_to(args.root.resolve()):
            raise ValueError('报告必须写在冻结副本之外')
        if has_reparse_component(args.output) or args.output.exists():
            raise ValueError('报告输出路径无效或已经存在')
        if args.root is None or args.workspace_id is None:
            raise ValueError('必须指定本轮隔离目录及目标 Workspace')
        if args.action == 'seal':
            result = seal_snapshot(args.root, args.workspace_id, stopped=args.stopped)
        else:
            result = inventory(args.root, args.workspace_id, subject=args.subject, student_id=args.student_id)
        with args.output.open('x', encoding='utf-8') as stream:
            json.dump(result, stream, ensure_ascii=False, indent=2, sort_keys=True)
        print(json.dumps({'ok': True, 'action': args.action, 'physical_deleted': False,
                          'business_data_modified': False}, ensure_ascii=False))
        return 0
    except (ValueError, OSError, KeyError, TypeError, RuntimeError, sqlite3.Error):
        # 不回显参数、路径、SQLite 内容或输入政策正文。
        print(json.dumps({'ok': False, 'error_code': 'governance_input_or_gate_failed'}, ensure_ascii=False))
        return 2


if __name__ == '__main__':
    raise SystemExit(main())
