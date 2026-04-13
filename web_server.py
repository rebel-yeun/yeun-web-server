#!/usr/bin/env python3
"""
워크로드 실행 시스템 - Flask 웹 서버
"""

from flask import Flask, render_template, jsonify, request
import os
import glob
import subprocess
import threading
import json
import re
import time
import signal
from datetime import datetime
from pathlib import Path

app = Flask(__name__)

# 기본 워크로드 폴더 경로
DEFAULT_WORKLOAD_DIR = "/home/rebellions/yeun/testvector/cr13/v3.2.0"
JOBS_DIR = "/home/rebellions/yeun/jobs"
RUN_SCRIPT = "/home/rebellions/yeun/run_workloads.sh"
VECTOR_GROUP_SCRIPTS = [
    "run_bert_large.sh",
    "run_retinanet.sh",
    "run_resnet50_ss.sh",
    "run_resnet50_ms.sh"
]

# jobs 디렉토리 생성
Path(JOBS_DIR).mkdir(exist_ok=True)

# Job 관리
class JobManager:
    def __init__(self):
        self.jobs = {}
        self.lock = threading.Lock()
    
    def create_job(self, workload, exec_time, workload_dir=None):
        """새 작업 생성"""
        if workload_dir is None:
            workload_dir = DEFAULT_WORKLOAD_DIR
        
        job_id = f"job_{int(time.time() * 1000)}"
        job = {
            'job_id': job_id,
            'workload': workload,
            'workload_dir': workload_dir,
            'exec_time': exec_time,
            'status': 'preparing',
            'process': None,
            'progress': {
                'stage': 'preparing',
                'elapsed': 0,
                'percentage': 0
            },
            'result': None,
            'start_time': datetime.now().isoformat(),
            'output_file': os.path.join(JOBS_DIR, f"{job_id}.txt")
        }
        
        with self.lock:
            self.jobs[job_id] = job
        
        return job_id
    
    def get_job(self, job_id):
        """작업 정보 조회"""
        with self.lock:
            return self.jobs.get(job_id)
    
    def update_job_status(self, job_id, status, progress=None, result=None):
        """작업 상태 업데이트"""
        with self.lock:
            if job_id in self.jobs:
                self.jobs[job_id]['status'] = status
                if progress:
                    self.jobs[job_id]['progress'] = progress
                if result:
                    self.jobs[job_id]['result'] = result
    
    def cancel_job(self, job_id):
        """작업 취소"""
        with self.lock:
            if job_id in self.jobs:
                process = self.jobs[job_id].get('process')
                if process and process.poll() is None:
                    try:
                        process.terminate()
                        self.jobs[job_id]['status'] = 'cancelled'
                        return True
                    except:
                        return False
        return False

job_manager = JobManager()


def _read_output_file(path):
    """출력 파일을 안전하게 읽기"""
    if not os.path.exists(path):
        return ""
    with open(path, 'r', encoding='utf-8', errors='replace') as f:
        return f.read()

def run_workload_background(job_id, workload_path, exec_time, is_script=False):
    """백그라운드에서 워크로드 실행"""
    job = job_manager.get_job(job_id)
    workload_dir = job['workload_dir']
    output_file = job['output_file']
    
    try:
        if is_script:
            cmd_parts = ['bash', workload_path, str(exec_time)]
        else:
            # .bin 워크로드는 기존 방식으로 rblntrace 직접 실행
            cmd_parts = [
                'bash', '-c',
                f'cd {workload_dir} && '
                f'rblntrace retrace --get_perf=2 --infer_idle_time_us=0 "{workload_path}" -e{exec_time}'
            ]
        
        with open(output_file, 'w') as outf:
            process = subprocess.Popen(
                cmd_parts,
                stdout=outf,
                stderr=subprocess.STDOUT,
                text=True
            )
            job_manager.jobs[job_id]['process'] = process
        
        # 프로세스 실행 모니터링
        monitor_workload_progress(job_id, output_file, exec_time)
        return_code = process.wait()
        
        # 완료 시 output 읽기
        output = _read_output_file(output_file)
        latest_job = job_manager.get_job(job_id)

        # 취소 상태는 유지
        if latest_job and latest_job.get('status') == 'cancelled':
            job_manager.update_job_status(job_id, 'cancelled', result={'output': output})
        elif return_code == 0:
            job_manager.update_job_status(job_id, 'completed', result={'output': output})
        else:
            job_manager.update_job_status(
                job_id,
                'error',
                result={
                    'error': f'프로세스 종료 코드: {return_code}',
                    'output': output
                }
            )
        
    except Exception as e:
        job_manager.update_job_status(
            job_id,
            'error',
            result={'error': str(e)}
        )

def monitor_workload_progress(job_id, output_file, exec_time):
    """워크로드 진행 상황 모니터링"""
    start_time = time.time()
    running_started = False
    running_start_time = None
    perf_pattern = re.compile(r'perf\(us\)', re.IGNORECASE)
    
    while True:
        try:
            job = job_manager.get_job(job_id)
            if not job:
                break

            process = job.get('process')
            if process is None:
                break

            content = _read_output_file(output_file)
            now = time.time()

            # perf(us) 출력 감지 시 running 시작
            if (not running_started) and perf_pattern.search(content):
                running_started = True
                running_start_time = now
                job_manager.update_job_status(
                    job_id,
                    'running',
                    progress={
                        'stage': 'running',
                        'elapsed': 0,
                        'percentage': 0
                    }
                )

            return_code = process.poll()

            # 프로세스가 끝난 경우 루프 종료 (상태 최종화는 run_workload_background에서 처리)
            if return_code is not None:
                if running_started and running_start_time is not None:
                    elapsed = max(0, int(now - running_start_time))
                    job_manager.update_job_status(
                        job_id,
                        'running',
                        progress={
                            'stage': 'running',
                            'elapsed': elapsed,
                            'percentage': 100
                        }
                    )
                else:
                    prep_elapsed = int(now - start_time)
                    job_manager.update_job_status(
                        job_id,
                        'preparing',
                        progress={
                            'stage': 'preparing',
                            'elapsed': prep_elapsed,
                            'percentage': 0
                        }
                    )
                break

            if running_started and running_start_time is not None:
                elapsed = int(now - running_start_time)
                percentage = min(99, int(elapsed * 100 / max(exec_time, 1)))
                job_manager.update_job_status(
                    job_id,
                    'running',
                    progress={
                        'stage': 'running',
                        'elapsed': elapsed,
                        'percentage': percentage
                    }
                )
            else:
                prep_elapsed = int(now - start_time)
                job_manager.update_job_status(
                    job_id,
                    'preparing',
                    progress={
                        'stage': 'preparing',
                        'elapsed': prep_elapsed,
                        'percentage': 0
                    }
                )

            time.sleep(0.5)
            
        except Exception as e:
            print(f"Error monitoring progress: {e}")
            time.sleep(1)


@app.route('/')
def index():
    """메인 페이지"""
    return render_template('index.html')


@app.route('/health')
def health():
    """헬스 체크"""
    return jsonify({'status': 'healthy'})


@app.route('/api/workload-folders')
def get_workload_folders():
    """워크로드 폴더 목록 API"""
    try:
        base_dir = "/home/rebellions/yeun/testvector"
        
        if not os.path.exists(base_dir):
            return jsonify({
                'success': False,
                'error': 'testvector 폴더가 존재하지 않습니다.'
            }), 404
        
        folders = []
        
        # 재귀적으로 폴더 탐색
        for root, dirs, files in os.walk(base_dir):
            # .bin 파일이 있는 폴더만 포함
            bin_files = [f for f in files if f.endswith('.bin')]
            if bin_files:
                # 상대 경로 계산
                rel_path = os.path.relpath(root, base_dir)
                folders.append(rel_path)
        
        # 기본 폴더를 맨 위로
        default_rel = os.path.relpath(DEFAULT_WORKLOAD_DIR, base_dir)
        if default_rel in folders:
            folders.remove(default_rel)
            folders.insert(0, default_rel)
        
        return jsonify({
            'success': True,
            'folders': folders,
            'default': default_rel
        })
    except Exception as e:
        return jsonify({
            'success': False,
            'error': str(e)
        }), 500


@app.route('/api/workloads')
def get_workloads():
    """워크로드 목록 API"""
    try:
        workload_dir_rel = request.args.get('workload_dir', 'cr13/v3.2.0')
        workload_dir = os.path.join("/home/rebellions/yeun/testvector", workload_dir_rel)
        
        if not os.path.exists(workload_dir):
            return jsonify({
                'success': False,
                'error': f'워크로드 폴더가 존재하지 않습니다: {workload_dir_rel}'
            }), 404
        
        # .bin 파일 모두 찾기
        pattern = os.path.join(workload_dir, "*.bin")
        files = sorted(glob.glob(pattern))
        
        # 파일명만 추출
        bin_workloads = [os.path.basename(f) for f in files]

        # 고정 그룹 스크립트(.sh) 추가
        script_workloads = [
            s for s in VECTOR_GROUP_SCRIPTS
            if os.path.exists(os.path.join(workload_dir, s))
        ]
        workloads = bin_workloads + script_workloads
        
        return jsonify({
            'success': True,
            'workloads': workloads,
            'count': len(workloads),
            'bin_count': len(bin_workloads),
            'script_count': len(script_workloads),
            'workload_dir': workload_dir_rel
        })
    except Exception as e:
        return jsonify({
            'success': False,
            'error': str(e)
        }), 500


@app.route('/api/run', methods=['POST'])
def run_workload():
    """워크로드 실행 API"""
    try:
        data = request.json
        workload = data.get('workload')
        exec_time = data.get('exec_time', 10)
        workload_dir_rel = data.get('workload_dir', 'cr13/v3.2.0')
        workload_dir = os.path.join("/home/rebellions/yeun/testvector", workload_dir_rel)
        
        if not workload:
            return jsonify({'success': False, 'error': '워크로드 선택 필요'}), 400
        
        try:
            exec_time = int(exec_time)
        except (TypeError, ValueError):
            return jsonify({'success': False, 'error': '실행 시간은 숫자여야 합니다'}), 400

        if exec_time <= 0:
            return jsonify({'success': False, 'error': '실행 시간은 0보다 커야 합니다'}), 400

        if not os.path.exists(workload_dir):
            return jsonify({'success': False, 'error': f'워크로드 폴더가 존재하지 않습니다: {workload_dir_rel}'}), 404
        
        workload_path = os.path.join(workload_dir, workload)
        
        if not os.path.exists(workload_path):
            return jsonify({'success': False, 'error': '워크로드 파일 없음'}), 404

        is_script = workload.endswith('.sh')
        if is_script and workload not in VECTOR_GROUP_SCRIPTS:
            return jsonify({'success': False, 'error': '허용되지 않은 스크립트입니다'}), 400
        
        # Job 생성
        job_id = job_manager.create_job(workload, exec_time, workload_dir)
        
        # 백그라운드 스레드에서 실행
        thread = threading.Thread(
            target=run_workload_background,
            args=(job_id, workload_path, exec_time, is_script),
            daemon=True
        )
        thread.start()
        
        return jsonify({
            'success': True,
            'job_id': job_id
        })
    
    except Exception as e:
        return jsonify({
            'success': False,
            'error': str(e)
        }), 500


@app.route('/api/job/<job_id>')
def get_job_status(job_id):
    """작업 상태 조회 API"""
    try:
        job = job_manager.get_job(job_id)
        
        if not job:
            return jsonify({
                'success': False,
                'error': '작업 없음'
            }), 404
        
        return jsonify({
            'success': True,
            'job': {
                'job_id': job['job_id'],
                'workload': job['workload'],
                'workload_dir': job.get('workload_dir', DEFAULT_WORKLOAD_DIR),
                'exec_time': job['exec_time'],
                'status': job['status'],
                'progress': job['progress'],
                'result': job['result'],
                'start_time': job['start_time']
            }
        })
    
    except Exception as e:
        return jsonify({
            'success': False,
            'error': str(e)
        }), 500


@app.route('/api/job/<job_id>/logs')
def get_job_logs(job_id):
    """작업 로그 조회 API (offset 기반 incremental fetch)"""
    try:
        job = job_manager.get_job(job_id)
        if not job:
            return jsonify({'success': False, 'error': '작업 없음'}), 404

        output_file = job.get('output_file')
        if not output_file or not os.path.exists(output_file):
            return jsonify({
                'success': True,
                'logs': '',
                'next_offset': 0,
                'eof': True
            })

        try:
            offset = int(request.args.get('offset', 0))
        except (TypeError, ValueError):
            offset = 0

        offset = max(0, offset)
        max_chunk = 65536

        with open(output_file, 'r', encoding='utf-8', errors='replace') as f:
            f.seek(0, os.SEEK_END)
            file_size = f.tell()

            if offset > file_size:
                offset = file_size

            f.seek(offset, os.SEEK_SET)
            logs = f.read(max_chunk)
            next_offset = f.tell()

        return jsonify({
            'success': True,
            'logs': logs,
            'next_offset': next_offset,
            'eof': next_offset >= file_size
        })

    except Exception as e:
        return jsonify({'success': False, 'error': str(e)}), 500


@app.route('/api/job/<job_id>/cancel', methods=['POST'])
def cancel_job(job_id):
    """작업 취소 API"""
    try:
        success = job_manager.cancel_job(job_id)
        
        return jsonify({
            'success': success,
            'message': '작업 취소됨' if success else '작업 취소 실패'
        })
    
    except Exception as e:
        return jsonify({
            'success': False,
            'error': str(e)
        }), 500


@app.route('/api/system-info')
def get_system_info():
    """시스템 정보 API"""
    try:
        # rbln-smi --json 실행
        result = subprocess.run(['rbln-smi', '--json'], capture_output=True, text=True, timeout=5)
        
        if result.returncode != 0:
            return jsonify({
                'success': False,
                'error': 'rbln-smi 실행 실패'
            }), 500
        
        data = json.loads(result.stdout)
        
        # 필요한 정보만 추출
        devices_info = []
        
        for device in data.get('devices', []):
            # 온도 파싱 (예: "34C" -> 34)
            temp_str = device.get('temperature', '0C').replace('C', '')
            try:
                temp = int(temp_str)
            except:
                temp = 0
            
            # 전력 파싱 (예: "142.7W" -> 142.7 또는 "143863000uW" -> 143.8W)
            power_str = device.get('card_power', '0uW')
            try:
                if 'uW' in power_str:
                    power_w = float(power_str.replace('uW', '')) / 1000000
                else:
                    power_w = float(power_str.replace('W', ''))
            except:
                power_w = 0
            
            # 메모리 파싱
            memory = device.get('memory', {})
            try:
                mem_used_bytes = int(memory.get('used', 0))
                mem_total_bytes = int(memory.get('total', 1))
                mem_used_gb = mem_used_bytes / (1024 ** 3)
                mem_total_gb = mem_total_bytes / (1024 ** 3)
            except:
                mem_used_gb = 0
                mem_total_gb = 1
            
            # 유틸리제이션
            util = float(device.get('util', 0))
            
            devices_info.append({
                'npu': device.get('npu', 0),
                'name': device.get('name', 'N/A'),
                'device': device.get('device', 'N/A'),
                'status': device.get('status', 'N/A'),
                'temperature': temp,
                'power': round(power_w, 1),
                'memory': {
                    'used': round(mem_used_gb, 2),
                    'total': round(mem_total_gb, 2)
                },
                'util': util
            })
        
        return jsonify({
            'success': True,
            'timestamp': datetime.now().isoformat(),
            'devices': devices_info
        })
    
    except Exception as e:
        return jsonify({
            'success': False,
            'error': str(e)
        }), 500


if __name__ == '__main__':
    print("=" * 50)
    print("🚀 워크로드 실행 시스템 시작")
    print("=" * 50)
    print(f"📂 기본 워크로드 폴더: {DEFAULT_WORKLOAD_DIR}")
    print(f"🌐 접속 주소: http://localhost:5000")
    print("=" * 50)
    print("")
    
    app.run(debug=True, host='0.0.0.0', port=5000)
