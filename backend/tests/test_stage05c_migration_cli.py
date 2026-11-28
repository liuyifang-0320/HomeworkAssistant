"""真实 CLI 子进程输出路径检查；只使用本轮 tmp_path 合成旧库。"""
import hashlib
import json
import os
from pathlib import Path
import subprocess
import sys

import pytest

from test_stage05c_migration import fixture, hashes
from app.migration import MigrationError,preflight,backup_bundle


SCRIPT=Path(__file__).resolve().parents[2]/'scripts'/'migrate_stage05c.py'


def command(paths,action,*extra):
    env={**os.environ,'PYTHONIOENCODING':'utf-8'}
    return subprocess.run([sys.executable,str(SCRIPT),action,'--source-db',str(paths[0]),
                           '--files-dir',str(paths[1]),'--exports-dir',str(paths[2]),
                           '--stopped','--isolated-copy',*map(str,extra)],capture_output=True,text=True,
                          encoding='utf-8',env=env,timeout=30)


def approve(paths,folder):
    binding=folder/'approved'/'binding.json'; report=folder/'approved'/'preflight.json'
    result=command(paths,'preflight','--binding-output',binding,'--legacy-user','legacy-admin',
                   '--legacy-workspace','legacy-workspace','--approval-ref','synthetic-cli-review',
                   '--report',report)
    assert result.returncode==0,result.stderr
    return binding,report


def test_cli_preflight_dryrun_migrate_success_keeps_source_unchanged(tmp_path):
    paths=fixture(tmp_path); before=hashes(paths[0].parent)
    binding,report=approve(paths,tmp_path)
    assert json.loads(report.read_text(encoding='utf-8'))['file_count']==7
    dry_report=tmp_path/'approved'/'dry-run.json'
    dry=command(paths,'dry-run','--binding',binding,'--report',dry_report)
    assert dry.returncode==0,dry.stderr
    assert json.loads(dry_report.read_text(encoding='utf-8'))['writes_performed'] is False
    target=tmp_path/'new-target'; final_report=tmp_path/'approved'/'migration.json'
    result=command(paths,'migrate','--binding',binding,'--target',target,'--report',final_report)
    assert result.returncode==0,result.stderr
    assert json.loads(final_report.read_text(encoding='utf-8'))['restore_verified']
    assert (target/'candidate'/'app.sqlite3').is_file()
    assert hashes(paths[0].parent)==before


@pytest.mark.parametrize('location',['source-root','source-files','source-exports','same-output','existing-output'])
def test_cli_rejects_unsafe_preflight_outputs_before_any_output(tmp_path,location):
    paths=fixture(tmp_path); before=hashes(paths[0].parent)
    output=tmp_path/'safe'/'binding.json'; report=tmp_path/'safe'/'report.json'
    if location=='source-root':
        report=paths[0].parent/'new-report.json'
    elif location=='source-files':
        output=paths[1]/'new-binding.json'
    elif location=='source-exports':
        report=paths[2]/'new-report.json'
    elif location=='same-output':
        report=output
    else:
        report=tmp_path/'already.json'; report.write_text('must-preserve',encoding='utf-8')
    result=command(paths,'preflight','--binding-output',output,'--report',report,
                   '--legacy-user','legacy-admin','--legacy-workspace','legacy-workspace',
                   '--approval-ref','synthetic-cli-review')
    assert result.returncode==2,result.stdout+result.stderr
    assert not output.exists()
    if location=='existing-output':
        assert report.read_text(encoding='utf-8')=='must-preserve'
    else:
        assert not report.exists()
    assert hashes(paths[0].parent)==before


@pytest.mark.parametrize('action',['dry-run','migrate'])
def test_cli_rejects_source_or_candidate_report_before_running_action(tmp_path,action):
    paths=fixture(tmp_path); before=hashes(paths[0].parent)
    binding,_=approve(paths,tmp_path)
    target=tmp_path/'must-not-exist-target'
    report=(target/'candidate'/'poison.json') if action=='migrate' else paths[1]/'poison.json'
    extras=['--binding',binding,'--report',report]
    if action=='migrate':
        extras+=['--target',target]
    result=command(paths,action,*extras)
    assert result.returncode==2,result.stdout+result.stderr
    assert not target.exists()
    assert not report.exists()
    assert hashes(paths[0].parent)==before


def test_cli_rejects_reparse_output_parent_before_any_output(tmp_path):
    paths=fixture(tmp_path); before=hashes(paths[0].parent)
    alias=tmp_path/'source-alias'
    if os.name=='nt':
        # Windows 普通目录 junction 不需要符号链接特权；仅创建/删除本测试空入口。
        result=subprocess.run(['cmd','/c','mklink','/J',str(alias),str(paths[1])],capture_output=True,timeout=10)
        if result.returncode:
            pytest.skip('当前环境不允许创建测试 junction')
    else:
        alias.symlink_to(paths[1],target_is_directory=True)
    try:
        result=command(paths,'preflight','--report',alias/'new-report.json')
        assert result.returncode==2,result.stdout+result.stderr
        assert not (paths[1]/'new-report.json').exists()
        assert hashes(paths[0].parent)==before
    finally:
        if os.name=='nt':
            os.rmdir(alias)
        else:
            alias.unlink()


def test_backup_helper_refuses_output_in_source_parent_without_mutation(tmp_path):
    paths=fixture(tmp_path); before=hashes(paths[0].parent)
    report=preflight(*paths,stopped=True,isolated_copy=True)
    output=paths[0].parent/'must-not-be-created.zip'
    with pytest.raises(MigrationError,match='源目录外'):
        backup_bundle(*paths,output,report)
    assert hashes(paths[0].parent)==before


def test_result_receipt_write_oserror_does_not_publish_candidate_database(tmp_path,monkeypatch):
    from app.migration import make_binding,migrate
    paths=fixture(tmp_path); before=hashes(paths[0].parent)
    report=preflight(*paths,stopped=True,isolated_copy=True)
    approved=make_binding(report,'legacy-admin','legacy-workspace','synthetic-receipt-failure')
    original_open=Path.open
    def failing_open(path,*args,**kwargs):
        if path.name=='MIGRATION_RESULT.pending.json':
            raise OSError('synthetic receipt disk full')
        return original_open(path,*args,**kwargs)
    monkeypatch.setattr(Path,'open',failing_open)
    with pytest.raises(OSError,match='synthetic receipt'):
        migrate(*paths,tmp_path/'failed-result',approved,stopped=True,isolated_copy=True)
    assert not (tmp_path/'failed-result'/'candidate'/'app.sqlite3').exists()
    assert hashes(paths[0].parent)==before
