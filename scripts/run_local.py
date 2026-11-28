"""Start the built application on this computer's loopback interface."""
import argparse
import json
import os
from pathlib import Path
import sys

ROOT = Path(__file__).resolve().parents[1]
CONFIG_KEYS = {'data_dir', 'port', 'registration_enabled'}


def read_config(path):
    if path is None:
        return {}
    config = json.loads(path.read_text(encoding='utf-8-sig'))
    if not isinstance(config, dict) or config.keys() - CONFIG_KEYS:
        raise ValueError('配置必须是包含 data_dir、port、registration_enabled 的 JSON 对象')
    if 'data_dir' in config:
        data_dir = config['data_dir']
        if not isinstance(data_dir, str) or not data_dir.strip():
            raise ValueError('data_dir 必须为非空路径字符串')
        config['data_dir'] = path.absolute().parent / data_dir
    if 'port' in config and type(config['port']) is not int:
        raise ValueError('port 必须为整数')
    if 'registration_enabled' in config and type(config['registration_enabled']) is not bool:
        raise ValueError('registration_enabled 必须为布尔值')
    return config


def main():
    parser = argparse.ArgumentParser(description='在 127.0.0.1 上运行收作业助手')
    parser.add_argument('--config', type=Path, help='本机 JSON 配置文件')
    parser.add_argument('--data-dir', type=Path, help='SQLite、上传及导出的存放目录')
    parser.add_argument('--port', type=int, help='监听端口，默认 8000')
    parser.add_argument('--allow-registration', action='store_true', help='允许从本机浏览器创建管理员账号')
    args = parser.parse_args()

    try:
        config = read_config(args.config)
    except (OSError, ValueError) as error:
        parser.error(f'无法读取配置：{error}')
    port = args.port if args.port is not None else config.get('port', 8000)
    if not 1024 <= port <= 65535:
        parser.error('监听端口必须介于 1024 和 65535 之间')
    dist = ROOT / 'frontend' / 'dist'
    if not (dist / 'index.html').is_file():
        parser.error('找不到构建结果，请先在 frontend 目录运行 npm ci 和 npm run build')

    sys.path.insert(0, str(ROOT / 'backend'))
    import uvicorn
    from app.main import create_app
    from app.storage import FileSystemStorage, has_reparse_component

    data_dir = Path(os.path.abspath(args.data_dir or config.get('data_dir', ROOT / 'data')))
    critical_paths = ('app.sqlite3', 'app.sqlite3-wal', 'app.sqlite3-shm', 'app.sqlite3-journal', 'files', 'exports')
    if has_reparse_component(data_dir) or any(has_reparse_component(data_dir / name) for name in critical_paths):
        parser.error('数据、数据库、上传和导出路径不可包含符号链接或重解析点')

    origin = f'http://127.0.0.1:{port}'
    registration_enabled = args.allow_registration or config.get('registration_enabled', False)
    app = create_app(
        data_dir=data_dir,
        admin_token='',
        storage=FileSystemStorage(data_dir / 'files'),
        frontend_dist=dist,
        public_base_url=origin,
        trusted_proxy_cidrs='',
        app_env='development',
        auth_enabled=True,
        operations_enabled=True,
        auth_method='username',
        auth_origin=origin,
        auth_cookie_secure=False,
        registration_enabled=registration_enabled,
    )
    uvicorn.run(app, host='127.0.0.1', port=port, workers=1, proxy_headers=False,
                access_log=False, server_header=False)


if __name__ == '__main__':
    main()
