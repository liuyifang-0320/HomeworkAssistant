"""可信操作者离线初始化首个普通管理员；不会启动服务或开放HTTP注册。"""
import argparse
import getpass
import json
from pathlib import Path
import secrets
import sys

ROOT=Path(__file__).resolve().parents[1]
sys.path.insert(0,str(ROOT/'backend'))
from app.candidate_initialization import InitializationError,initialize_first_admin


def main():
    parser=argparse.ArgumentParser(description='仅明确新空v10离线候选：首个普通Workspace管理员；不迁移不开放注册')
    parser.add_argument('--data-root',type=Path,required=True)
    parser.add_argument('--retired-root',type=Path,required=True)
    parser.add_argument('--dataset-id',required=True)
    parser.add_argument('--delivery',type=Path,required=True,help='已存在0700私有目录中的全新0600交付文件，不能位于files/exports')
    parser.add_argument('--username',required=True)
    parser.add_argument('--stopped',action='store_true',help='明确声明候选已停，工具也获取候选worker锁')
    parser.add_argument('--isolated',action='store_true',help='明确声明独立新数据集，不是旧生产目录')
    parser.add_argument('--generate-password',action='store_true',help='生成随机密码只存私有交付文件，不输出到终端')
    args=parser.parse_args()
    if args.generate_password:password=confirmation=secrets.token_urlsafe(40)
    else:
        if not sys.stdin.isatty():
            print(json.dumps({'initialized':False,'error_code':'interactive_password_required'},ensure_ascii=False));return 2
        password=getpass.getpass('新密码（不回显）：');confirmation=getpass.getpass('确认新密码（不回显）：')
    try:
        result=initialize_first_admin(args.data_root,args.delivery,retired_root=args.retired_root,dataset_id=args.dataset_id,
            username=args.username,password=password,confirm_password=confirmation,stopped=args.stopped,isolated=args.isolated)
    except InitializationError as error:
        print(json.dumps({'initialized':False,'error_code':error.code},ensure_ascii=False));return 2
    except (OSError,ValueError,RuntimeError):
        # 不回显异常路径、密码或恢复码。
        print(json.dumps({'initialized':False,'error_code':'initialization_failed'},ensure_ascii=False));return 2
    print(json.dumps(result,ensure_ascii=False));return 0


if __name__=='__main__':raise SystemExit(main())
