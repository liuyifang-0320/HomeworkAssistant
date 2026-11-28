"""Stage05C 本地停机隔离副本 CLI；不停止服务、不部署、不触碰生产路径。"""
from __future__ import annotations
import argparse
import json
import sqlite3
from pathlib import Path
import sys
from zipfile import BadZipFile

sys.path.insert(0,str(Path(__file__).resolve().parents[1]/'backend'))
from app.migration import MigrationError,preflight,make_binding,dry_run,migrate,restore_bundle,_checked,_inside


def checked_outputs(args):
    """先检查全部输出位置；只读动作不能把报告或绑定写进源对象集合。"""
    if args.action=='restore':
        return {}
    source=_checked(args.source_db)
    excluded=[source.parent,_checked(args.files_dir),_checked(args.exports_dir)]
    if args.action=='migrate':
        excluded.append(_checked(args.target))
    outputs={}
    for name in ('binding_output','report'):
        value=getattr(args,name,None)
        if value is None:
            continue
        path=_checked(value)
        if path.exists():
            raise MigrationError('输出必须是尚不存在的新文件，不能覆盖：'+name)
        if any(_inside(path,root) for root in excluded):
            raise MigrationError('输出不能位于源数据、对象目录或迁移目标内：'+name)
        if any(path==other for other in outputs.values()):
            raise MigrationError('报告与审批绑定不能使用同一个输出路径')
        outputs[name]=path
    return outputs


def write_output(args,name,value,outputs):
    # 创建父目录前再次检查解析后的完整路径，避免预检之后沿符号路径写文件。
    refreshed=checked_outputs(args)
    path=refreshed[name]
    if path!=outputs[name]:
        raise MigrationError('输出解析位置发生变化')
    path.parent.mkdir(parents=True,exist_ok=True)
    if _checked(path)!=path:
        raise MigrationError('输出父目录解析位置发生变化')
    with path.open('x',encoding='utf-8') as stream:
        json.dump(value,stream,ensure_ascii=False,indent=2)


def main(argv=None):
    parser=argparse.ArgumentParser(description='Stage05C 只读预检及新目录离线迁移；真实备份禁止放入 Review ZIP')
    sub=parser.add_subparsers(dest='action',required=True)
    for action in ('preflight','dry-run','migrate'):
        cmd=sub.add_parser(action)
        cmd.add_argument('--source-db',required=True,type=Path)
        cmd.add_argument('--files-dir',required=True,type=Path)
        cmd.add_argument('--exports-dir',required=True,type=Path)
        cmd.add_argument('--stopped',action='store_true')
        cmd.add_argument('--isolated-copy',action='store_true')
        cmd.add_argument('--report',type=Path)
        if action=='preflight':
            cmd.add_argument('--binding-output',type=Path)
            cmd.add_argument('--legacy-user')
            cmd.add_argument('--legacy-workspace')
            cmd.add_argument('--approval-ref')
        else:
            cmd.add_argument('--binding',required=True,type=Path)
        if action=='migrate':
            cmd.add_argument('--target',required=True,type=Path)
    cmd=sub.add_parser('restore')
    cmd.add_argument('--backup',required=True,type=Path)
    cmd.add_argument('--target',required=True,type=Path)
    args=parser.parse_args(argv)
    try:
        outputs=checked_outputs(args)
        if args.action=='restore':
            result=restore_bundle(args.backup,args.target)
        else:
            options={'stopped':args.stopped,'isolated_copy':args.isolated_copy}
            if args.action=='preflight':
                result=preflight(args.source_db,args.files_dir,args.exports_dir,**options)
                if args.binding_output:
                    binding=make_binding(result,args.legacy_user,args.legacy_workspace,args.approval_ref)
                    write_output(args,'binding_output',binding,outputs)
                    # 后续报告写入时仍校验全部路径，但已经写出的同轮绑定是合法产物。
                    args.binding_output=None
            else:
                binding=json.loads(args.binding.read_text(encoding='utf-8-sig'))
                if args.action=='dry-run':
                    result=dry_run(args.source_db,args.files_dir,args.exports_dir,binding,**options)
                else:
                    result=migrate(args.source_db,args.files_dir,args.exports_dir,args.target,binding,**options)
            if args.report:
                write_output(args,'report',result,outputs)
        summary={key:value for key,value in result.items() if key not in ('objects','candidate_files','candidate_exports')}
        print(json.dumps({'结果':'通过','动作':args.action,'摘要':summary},ensure_ascii=False,indent=2))
        return 0
    except (MigrationError,OSError,ValueError,sqlite3.Error,BadZipFile) as error:
        print(json.dumps({'结果':'拒绝','动作':args.action,'原因':str(error)},ensure_ascii=False),file=sys.stderr)
        return 2


if __name__=='__main__':
    raise SystemExit(main())
