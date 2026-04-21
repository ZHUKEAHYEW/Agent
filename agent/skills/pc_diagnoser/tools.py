import psutil
import platform
import subprocess
import json
from datetime import datetime

def get_gpu_info_mac():
    """获取 Mac 芯片的具体型号"""
    try:
        cmd = "system_profiler SPDisplaysDataType | grep 'Chipset Model'"
        output = subprocess.check_output(cmd, shell=True).decode('utf-8')
        return output.split(':')[-1].strip()
    except Exception:
        return "Apple Silicon (Unified Memory)"

def _build_diagnosis_advice(cpu_usage: float, mem_percent: float, disk_percent: float) -> list[str]:
    advice = []
    if mem_percent > 85:
        advice.append("内存告急")
    if disk_percent > 90:
        advice.append("磁盘空间不足，建议清理")
    if cpu_usage > 70:
        advice.append("CPU 负载较高")
    if not advice:
        advice.append("系统运行良好")
    return advice


def Diagnoser(top_n_apps: int = 5) -> str:
    """
    对 Mac 进行深度全面诊断，并返回结构化数据(JSON)。
    仅返回检测数据，不直接生成长文本报告。
    """
    if isinstance(top_n_apps, int):
        parsed_top_n = top_n_apps
    elif isinstance(top_n_apps, str) and top_n_apps.strip().isdigit():
        parsed_top_n = int(top_n_apps.strip())
    else:
        parsed_top_n = 5
    top_n_apps = parsed_top_n
    top_n_apps = max(1, min(top_n_apps, 20))

    # ---基础硬件与全局状态 ---
    cpu_name = platform.processor() or "Apple Silicon"
    cpu_cores = psutil.cpu_count(logical=False)
    cpu_usage = psutil.cpu_percent(interval=0.3)
    
    gpu_name = get_gpu_info_mac()
    
    mem = psutil.virtual_memory()
    mem_total = mem.total / (1024**3)
    mem_percent = mem.percent
    
    disk = psutil.disk_usage('/')
    disk_free = disk.free / (1024**3)
    disk_percent = disk.percent

    # ---内存进程扫描 ---
    processes = []
    for proc in psutil.process_iter(['name', 'memory_info']):
        try:
            m_info = proc.info.get('memory_info')
            if m_info and hasattr(m_info, 'rss'):
                mb = m_info.rss / (1024 * 1024)
                if mb > 100:  # 过滤掉低于 100MB 的，聚焦真正的影响者
                    processes.append((proc.info['name'] or "Unknown", mb))
        except (psutil.NoSuchProcess, psutil.AccessDenied):
            continue
    
    # --- 排序 ---
    processes.sort(key=lambda x: x[1], reverse=True)
    top_apps = processes[:top_n_apps]

    payload = {
        "status": "ok",
        "tool": "Diagnoser",
        "timestamp": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        "hardware": {
            "cpu_name": cpu_name,
            "cpu_cores_physical": int(cpu_cores or 0),
            "gpu_name": gpu_name,
        },
        "realtime_load": {
            "cpu_usage_percent": round(float(cpu_usage), 1),
            "memory_total_gb": round(float(mem_total), 1),
            "memory_usage_percent": round(float(mem_percent), 1),
        },
        "disk": {
            "mount": "/",
            "free_gb": round(float(disk_free), 1),
            "used_percent": round(float(disk_percent), 1),
        },
        "top_memory_apps": [
            {"name": str(name), "memory_mb": round(float(mb), 1)}
            for name, mb in top_apps
        ],
        "advice": _build_diagnosis_advice(cpu_usage, mem_percent, disk_percent),
    }
    return json.dumps(payload, ensure_ascii=False)


# --- 核心：配置大模型的工具清单 ---
SKILL_MANIFEST = {
    "tools": [
        {
            "name": "Diagnoser",
            "func": Diagnoser,
            "spec": {
                "type": "function",
                "function": {
                    "name": "Diagnoser",
                    "description": "对 Mac 进行深度诊断并返回结构化数据(JSON)：硬件信息、实时负载、磁盘状态、内存占用应用列表、诊断建议。你需要完整陈述，不能只是大致分析",
                    "parameters": {
                        "type": "object",
                        "properties": {
                            "top_n_apps": {
                                "type": "integer",
                                "description": "需要返回的占用内存最高的 App 数量，默认是 5"
                            }
                        }
                    }
                }
            }
        }
    ]
}
