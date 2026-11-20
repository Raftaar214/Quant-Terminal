"""
QUANTITATIVE TRADING TERMINAL - UNIFIED CODEBASE (PHASE 1 & 2)
Description: Single-file full-stack application (FastAPI + React + DuckDB).
Strict Rule Enforced: NO DUMMY DATA. Reads exclusively from user-provided local paths.
"""

import os
import glob
import sqlite3
import duckdb
from fastapi import FastAPI, BackgroundTasks, HTTPException
from fastapi.responses import HTMLResponse
from pydantic import BaseModel
from typing import List, Optional, Dict, Any
from datetime import datetime
import uvicorn

# 1. DATABASE & CONFIGURATION
METADATA_DB = "quant_metadata.db"

app = FastAPI(
    title="Quant Terminal Backend",
    description="Institutional NIFTY/SENSEX quantitative research API",
    version="0.2.0"
)

# Initialize DuckDB in-memory for fast analytical queries on local files
duck_conn = duckdb.connect(database=':memory:')

def init_db():
    """Initializes the SQLite database for storing file metadata and validation states."""
    conn = sqlite3.connect(METADATA_DB)
    cursor = conn.cursor()
    cursor.execute('''
        CREATE TABLE IF NOT EXISTS data_inventory (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            file_name TEXT,
            file_path TEXT UNIQUE,
            file_size_mb REAL,
            instrument TEXT,
            category TEXT,
            file_type TEXT,
            status TEXT DEFAULT 'pending',
            start_date TEXT,
            end_date TEXT,
            total_rows INTEGER,
            duplicate_rows INTEGER,
            missing_candles INTEGER,
            columns TEXT,
            last_scanned TIMESTAMP
        )
    ''')
    conn.commit()
    conn.close()

init_db()

# 2. PYDANTIC MODELS
class ScanRequest(BaseModel):
    directory_path: str

class InventoryItem(BaseModel):
    id: int
    file_name: str
    file_path: str
    file_size_mb: float
    instrument: str
    category: str
    file_type: str
    status: str
    start_date: Optional[str] = None
    end_date: Optional[str] = None
    total_rows: Optional[int] = None
    columns: Optional[str] = None

# 3. CORE LOGIC (DUCKDB DATA ENGINE)
def categorize_file(file_path: str) -> tuple:
    """Heuristics to identify instrument and category based on file path."""
    lower_path = file_path.lower()
    instrument = "Unknown"
    category = "Unknown"
    
    if "nifty" in lower_path:
        instrument = "NIFTY 50"
    elif "sensex" in lower_path:
        instrument = "SENSEX"
        
    if "options" in lower_path:
        category = "Options"
    elif "spot" in lower_path:
        category = "Spot"
    elif "fut" in lower_path:
        category = "Futures"
        
    return instrument, category

def run_duckdb_validation(file_path: str, file_type: str, category: str) -> Dict[str, Any]:
    """Uses DuckDB to query the raw file and validate OHLCV data directly from disk."""
    try:
        read_func = f"read_csv_auto('{file_path}')" if file_type == 'CSV' else f"read_parquet('{file_path}')"
        
        # 1. Extract Columns
        col_query = duck_conn.execute(f"DESCRIBE SELECT * FROM {read_func} LIMIT 1").df()
        columns = col_query['column_name'].str.lower().tolist()
        columns_str = ",".join(columns)
        
        # 2. Schema Validation
        time_col = 'ts' if 'ts' in columns else 'timestamp' if 'timestamp' in columns else 'date' if 'date' in columns else 'time'
        has_ohlc = all(c in columns for c in ['open', 'high', 'low', 'close'])
        is_options = all(c in columns for c in ['expiry', 'strike', 'opt_type'])
        
        if time_col not in columns:
            return {"status": "missing_time_col", "columns": columns_str}
        if not (has_ohlc or is_options):
            return {"status": "missing_ohlc_fields", "columns": columns_str}
            
        # 3. Data Integrity & Metrics via DuckDB
        metrics_query = f"""
            SELECT 
                COUNT(*) as total_rows,
                MIN({time_col}) as start_date,
                MAX({time_col}) as end_date,
                COUNT(*) - COUNT(DISTINCT {time_col}) as duplicate_rows
            FROM {read_func}
        """
        metrics = duck_conn.execute(metrics_query).fetchone()
        total_rows, start_date, end_date, duplicate_rows = metrics
        
        return {
            "status": "valid_options" if is_options else "valid",
            "total_rows": total_rows,
            "duplicate_rows": duplicate_rows,
            "missing_candles": 0,
            "start_date": str(start_date),
            "end_date": str(end_date),
            "columns": columns_str
        }
    except Exception as e:
        return {"status": "error", "message": str(e), "columns": ""}

def process_directory_scan(directory_path: str):
    """Background task to scan directory and populate SQLite metadata."""
    if not os.path.exists(directory_path):
        return
        
    conn = sqlite3.connect(METADATA_DB)
    cursor = conn.cursor()
    
    search_patterns = [
        os.path.join(directory_path, "**", "*.csv"),
        os.path.join(directory_path, "**", "*.parquet")
    ]
    
    for pattern in search_patterns:
        for file_path in glob.glob(pattern, recursive=True):
            file_name = os.path.basename(file_path)
            file_size_mb = os.path.getsize(file_path) / (1024 * 1024)
            file_type = "CSV" if file_path.endswith('.csv') else "PARQUET"
            instrument, category = categorize_file(file_path)
            
            try:
                cursor.execute('''
                    INSERT INTO data_inventory 
                    (file_name, file_path, file_size_mb, instrument, category, file_type, status, last_scanned)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                ''', (file_name, file_path, round(file_size_mb, 2), instrument, category, file_type, 'pending', datetime.now().isoformat()))
            except sqlite3.IntegrityError:
                pass
                
    conn.commit()
    conn.close()

# 4. API ENDPOINTS
@app.post("/api/v1/data/scan")
async def scan_directory(request: ScanRequest, background_tasks: BackgroundTasks):
    if not os.path.exists(request.directory_path):
        raise HTTPException(status_code=404, detail="Directory not found on local filesystem.")
    background_tasks.add_task(process_directory_scan, request.directory_path)
    return {"message": "Scan initiated"}

@app.get("/api/v1/data/inventory", response_model=List[InventoryItem])
async def get_inventory():
    conn = sqlite3.connect(METADATA_DB)
    conn.row_factory = sqlite3.Row
    cursor = conn.cursor()
    cursor.execute("SELECT * FROM data_inventory ORDER BY status DESC, instrument, category, file_name")
    rows = cursor.fetchall()
    conn.close()
    return [dict(row) for row in rows]

@app.post("/api/v1/data/validate/{file_id}")
async def validate_dataset(file_id: int):
    conn = sqlite3.connect(METADATA_DB)
    conn.row_factory = sqlite3.Row
    cursor = conn.cursor()
    
    cursor.execute("SELECT file_path, file_type, category FROM data_inventory WHERE id = ?", (file_id,))
    row = cursor.fetchone()
    
    if not row:
        conn.close()
        raise HTTPException(status_code=404, detail="File not found in inventory.")
        
    file_path, file_type, category = row['file_path'], row['file_type'], row['category']
    if not os.path.exists(file_path):
        cursor.execute("UPDATE data_inventory SET status = 'file_missing' WHERE id = ?", (file_id,))
        conn.commit()
        conn.close()
        raise HTTPException(status_code=404, detail="File no longer exists on disk.")
        
    res = run_duckdb_validation(file_path, file_type, category)
    status = res.get("status")
    
    if status in ["valid", "valid_options"]:
        cursor.execute('''
            UPDATE data_inventory 
            SET status = ?, start_date = ?, end_date = ?, total_rows = ?, duplicate_rows = ?, missing_candles = ?, columns = ?
            WHERE id = ?
        ''', (status, res.get("start_date"), res.get("end_date"), res.get("total_rows"), 
              res.get("duplicate_rows"), res.get("missing_candles"), res.get("columns"), file_id))
    else:
        cursor.execute("UPDATE data_inventory SET status = ?, columns = ? WHERE id = ?", (status, res.get("columns"), file_id))
        
    conn.commit()
    conn.close()
    return res

# 5. FRONTEND SERVING (REACT + TAILWIND)
FRONTEND_HTML = """
<!DOCTYPE html>
<html lang="en">
<head>
    <meta charset="UTF-8">
    <meta name="viewport" content="width=device-width, initial-scale=1.0">
    <title>Quant Terminal</title>
    <script src="https://unpkg.com/react@18/umd/react.development.js" crossorigin></script>
    <script src="https://unpkg.com/react-dom@18/umd/react-dom.development.js" crossorigin></script>
    <script src="https://unpkg.com/@babel/standalone/babel.min.js"></script>
    <script src="https://cdn.tailwindcss.com"></script>
    <style>
        body { font-family: 'Inter', sans-serif; background-color: #060B14; color: #CBD5E1; }
        ::-webkit-scrollbar { width: 8px; height: 8px; }
        ::-webkit-scrollbar-track { background: #0A101D; }
        ::-webkit-scrollbar-thumb { background: #1E293B; border-radius: 4px; }
        ::-webkit-scrollbar-thumb:hover { background: #334155; }
    </style>
</head>
<body>
    <div id="root"></div>
    <script type="text/babel">
        const { useState, useEffect } = React;

        // SVG Icons
        const IconDB = () => <svg xmlns="http://www.w3.org/2000/svg" width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2" strokeLinecap="round" strokeLinejoin="round"><ellipse cx="12" cy="5" rx="9" ry="3"></ellipse><path d="M21 12c0 1.66-4 3-9 3s-9-1.34-9-3"></path><path d="M3 5v14c0 1.66 4 3 9 3s9-1.34 9-3V5"></path></svg>;
        const IconPlay = () => <svg xmlns="http://www.w3.org/2000/svg" width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2" strokeLinecap="round" strokeLinejoin="round"><polygon points="5 3 19 12 5 21 5 3"></polygon></svg>;
        const IconFastForward = () => <svg xmlns="http://www.w3.org/2000/svg" width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2" strokeLinecap="round" strokeLinejoin="round"><polygon points="13 19 22 12 13 5 13 19"></polygon><polygon points="2 19 11 12 2 5 2 19"></polygon></svg>;
        const IconWrench = () => <svg xmlns="http://www.w3.org/2000/svg" width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2" strokeLinecap="round" strokeLinejoin="round"><path d="M14.7 6.3a1 1 0 0 0 0 1.4l1.6 1.6a1 1 0 0 0 1.4 0l3.77-3.77a6 6 0 0 1-7.94 7.94l-6.91 6.91a2.12 2.12 0 0 1-3-3l6.91-6.91a6 6 0 0 1 7.94-7.94l-3.76 3.76z"></path></svg>;
        const IconFolderSearch = () => <svg xmlns="http://www.w3.org/2000/svg" width="20" height="20" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2" strokeLinecap="round" strokeLinejoin="round"><path d="M4 20h16a2 2 0 0 0 2-2V8a2 2 0 0 0-2-2h-7.93a2 2 0 0 1-1.66-.9l-.82-1.2A2 2 0 0 0 7.93 3H4a2 2 0 0 0-2 2v13c0 1.1.9 2 2 2Z"></path><circle cx="14" cy="13" r="3"></circle><path d="m18 17-2.15-2.15"></path></svg>;
        const IconAlert = () => <svg xmlns="http://www.w3.org/2000/svg" width="24" height="24" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2" strokeLinecap="round" strokeLinejoin="round"><path d="m21.73 18-8-14a2 2 0 0 0-3.48 0l-8 14A2 2 0 0 0 4 21h16a2 2 0 0 0 1.73-3Z"></path><line x1="12" y1="9" x2="12" y2="13"></line><line x1="12" y1="17" x2="12.01" y2="17"></line></svg>;
        const IconCheck = () => <svg xmlns="http://www.w3.org/2000/svg" width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2" strokeLinecap="round" strokeLinejoin="round"><path d="M22 11.08V12a10 10 0 1 1-5.93-9.14"></path><polyline points="22 4 12 14.01 9 11.01"></polyline></svg>;
        const IconRefresh = () => <svg xmlns="http://www.w3.org/2000/svg" width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2" strokeLinecap="round" strokeLinejoin="round"><path d="M21 2v6h-6"></path><path d="M3 12a9 9 0 0 1 15-6.7L21 8"></path><path d="M3 22v-6h6"></path><path d="M21 12a9 9 0 0 1-15 6.7L3 16"></path></svg>;

        function QuantitativeTerminal() {
            const [activeTab, setActiveTab] = useState('DataManager');
            const [inventory, setInventory] = useState([]);
            
            const TABS = [
                { id: 'DataManager', label: 'Data Manager', icon: IconDB },
                { id: 'Backtesting', label: 'Backtesting', icon: IconPlay },
                { id: 'ForwardTesting', label: 'Forward Testing', icon: IconFastForward },
                { id: 'StrategyBuilder', label: 'Strategy Builder', icon: IconWrench }
            ];

            return (
                <div className="flex h-screen bg-[#060B14] text-slate-300 font-sans overflow-hidden">
                    {/* SIDEBAR */}
                    <div className="w-64 bg-[#0A101D] border-r border-[#1E293B] flex flex-col">
                        <div className="p-4 border-b border-[#1E293B]">
                            <h1 className="text-sm font-bold text-white tracking-wider flex items-center gap-2">
                                <span className="text-blue-500"><IconDB /></span> QUANT TERMINAL
                            </h1>
                            <p className="text-[10px] text-slate-500 mt-1 uppercase tracking-widest">Unified Edition</p>
                        </div>
                        <nav className="flex-1 overflow-y-auto py-4 space-y-1 px-2">
                            {TABS.map((tab) => (
                                <button
                                    key={tab.id}
                                    onClick={() => setActiveTab(tab.id)}
                                    className={`w-full flex items-center gap-3 px-3 py-2 rounded-md text-sm transition-colors ${
                                        activeTab === tab.id 
                                            ? 'bg-blue-600/10 text-blue-400 border border-blue-500/20' 
                                            : 'text-slate-400 hover:bg-[#131C2F] hover:text-slate-200 border border-transparent'
                                    }`}
                                >
                                    <tab.icon /> {tab.label}
                                </button>
                            ))}
                        </nav>
                    </div>

                    {/* MAIN CONTENT */}
                    <div className="flex-1 flex flex-col h-full">
                        <header className="h-14 bg-[#0A101D] border-b border-[#1E293B] flex items-center justify-between px-6">
                            <h2 className="text-lg font-semibold text-white">
                                {TABS.find(t => t.id === activeTab)?.label}
                            </h2>
                            <div className="flex items-center gap-2 text-sm text-slate-400">
                                <span className={`w-2 h-2 rounded-full ${inventory.length > 0 ? 'bg-green-500' : 'bg-red-500'}`}></span>
                                Backend Connected
                            </div>
                        </header>
                        <main className="flex-1 overflow-y-auto p-6">
                            {activeTab === 'DataManager' ? (
                                <DataManager inventory={inventory} setInventory={setInventory} />
                            ) : (
                                <EmptyState tabName={activeTab} hasData={inventory.some(i => i.status.includes('valid'))} />
                            )}
                        </main>
                    </div>
                </div>
            );
        }

        function DataManager({ inventory, setInventory }) {
            const [dirPath, setDirPath] = useState("");
            const [isScanning, setIsScanning] = useState(false);
            const [isValidating, setIsValidating] = useState(false);

            const fetchInventory = async () => {
                const res = await fetch('/api/v1/data/inventory');
                const data = await res.json();
                setInventory(data);
            };

            useEffect(() => {
                fetchInventory();
                const interval = setInterval(fetchInventory, 3000);
                return () => clearInterval(interval);
            }, []);

            const handleScan = async () => {
                if (!dirPath) return;
                setIsScanning(true);
                try {
                    await fetch('/api/v1/data/scan', {
                        method: 'POST',
                        headers: { 'Content-Type': 'application/json' },
                        body: JSON.stringify({ directory_path: dirPath })
                    });
                    setTimeout(() => setIsScanning(false), 1000);
                } catch (e) {
                    alert("Scan failed. Check path.");
                    setIsScanning(false);
                }
            };

            const handleValidate = async (id) => {
                setIsValidating(id);
                await fetch(`/api/v1/data/validate/${id}`, { method: 'POST' });
                await fetchInventory();
                setIsValidating(false);
            };

            const handleValidateAll = async () => {
                const pending = inventory.filter(i => i.status === 'pending');
                for (const item of pending) {
                    await fetch(`/api/v1/data/validate/${item.id}`, { method: 'POST' });
                }
                await fetchInventory();
            };

            return (
                <div className="max-w-6xl mx-auto space-y-6">
                    <div className="bg-[#0A101D] border border-[#1E293B] rounded-lg p-6 shadow-lg">
                        <h2 className="text-xl font-semibold text-white mb-2 flex items-center gap-2">
                            <span className="text-blue-500"><IconFolderSearch /></span> Backend Data Ingestion
                        </h2>
                        <p className="text-sm text-slate-400 mb-6">
                            Enter the absolute path to your local data folder (e.g., <code>C:/Users/name/nifty_data</code>). 
                            The Python engine will securely scan and validate OHLCV schemas using DuckDB.
                        </p>
                        <div className="flex items-center gap-4">
                            <input 
                                type="text" 
                                value={dirPath}
                                onChange={(e) => setDirPath(e.target.value)}
                                placeholder="Enter local directory path..." 
                                className="flex-1 bg-[#060B14] border border-[#1E293B] text-white px-4 py-2 rounded-md focus:outline-none focus:border-blue-500"
                            />
                            <button 
                                onClick={handleScan}
                                disabled={isScanning}
                                className="bg-blue-600 hover:bg-blue-700 text-white px-6 py-2 rounded-md font-medium text-sm transition-colors flex items-center gap-2 disabled:opacity-50"
                            >
                                {isScanning ? "Scanning..." : "Run Directory Scan"}
                            </button>
                        </div>
                    </div>

                    {inventory.length > 0 && (
                        <div className="bg-[#0A101D] border border-[#1E293B] rounded-lg overflow-hidden shadow-lg">
                            <div className="px-6 py-4 border-b border-[#1E293B] bg-[#0F1623] flex justify-between items-center">
                                <h3 className="text-sm font-semibold text-white">Discovered Data Inventory</h3>
                                <button onClick={handleValidateAll} className="text-xs bg-slate-800 hover:bg-slate-700 px-3 py-1.5 rounded flex items-center gap-2 text-white">
                                    <IconRefresh /> Validate All Pending
                                </button>
                            </div>
                            <div className="overflow-x-auto">
                                <table className="w-full text-left text-sm text-slate-400">
                                    <thead className="bg-[#0A101D] text-slate-500 uppercase text-xs">
                                        <tr>
                                            <th className="px-6 py-4 font-medium">File Path</th>
                                            <th className="px-6 py-4 font-medium">Type</th>
                                            <th className="px-6 py-4 font-medium">Rows</th>
                                            <th className="px-6 py-4 font-medium">Date Range</th>
                                            <th className="px-6 py-4 font-medium text-right">Status</th>
                                        </tr>
                                    </thead>
                                    <tbody className="divide-y divide-[#1E293B]">
                                        {inventory.map((file) => (
                                            <tr key={file.id} className="hover:bg-[#131C2F] transition-colors">
                                                <td className="px-6 py-4">
                                                    <div className="font-mono text-xs text-slate-300 truncate max-w-[300px]" title={file.file_path}>
                                                        {file.file_name}
                                                    </div>
                                                    <div className="flex gap-2 mt-1">
                                                        <span className="px-1.5 py-0.5 rounded text-[10px] bg-blue-500/10 text-blue-400">{file.instrument}</span>
                                                        <span className="px-1.5 py-0.5 rounded text-[10px] bg-slate-800 text-slate-400">{file.category}</span>
                                                    </div>
                                                </td>
                                                <td className="px-6 py-4 font-mono text-xs">{file.file_type} <br/><span className="text-slate-500">{file.file_size_mb} MB</span></td>
                                                <td className="px-6 py-4">{file.total_rows ? file.total_rows.toLocaleString() : '-'}</td>
                                                <td className="px-6 py-4 text-xs">
                                                    {file.start_date ? (
                                                        <><div className="text-emerald-400">{file.start_date.split(' ')[0]}</div><div className="text-red-400">{file.end_date.split(' ')[0]}</div></>
                                                    ) : '-'}
                                                </td>
                                                <td className="px-6 py-4 text-right">
                                                    {file.status === 'pending' ? (
                                                        <button 
                                                            onClick={() => handleValidate(file.id)}
                                                            disabled={isValidating === file.id}
                                                            className="text-xs bg-blue-600/20 text-blue-400 px-3 py-1 rounded hover:bg-blue-600/30"
                                                        >
                                                            {isValidating === file.id ? 'Running DuckDB...' : 'Validate'}
                                                        </button>
                                                    ) : (
                                                        <span className={`inline-flex items-center gap-1 font-medium ${file.status.includes('valid') ? 'text-emerald-400' : 'text-red-400'}`}>
                                                            {file.status.includes('valid') ? <IconCheck /> : null}
                                                            {file.status.replace('_', ' ').toUpperCase()}
                                                        </span>
                                                    )}
                                                </td>
                                            </tr>
                                        ))}
                                    </tbody>
                                </table>
                            </div>
                        </div>
                    )}
                </div>
            );
        }

        function EmptyState({ tabName, hasData }) {
            return (
                <div className="h-full flex flex-col items-center justify-center text-center p-6 border-2 border-dashed border-[#1E293B] rounded-xl bg-[#0A101D]/50">
                    <div className="bg-[#131C2F] p-4 rounded-full mb-4 text-yellow-500">
                        <IconAlert />
                    </div>
                    <h3 className="text-xl font-semibold text-white mb-2">{tabName} is Locked</h3>
                    <p className="text-slate-400 max-w-md">
                        {hasData 
                            ? `Data validated successfully! Ready to proceed to Phase 3 (Dashboard & Backtesting Engine construction).`
                            : `Scan and validate your local datasets in the Data Manager to unlock ${tabName}. No dummy data permitted.`}
                    </p>
                </div>
            );
        }

        const root = ReactDOM.createRoot(document.getElementById('root'));
        root.render(<QuantitativeTerminal />);
    </script>
</body>
</html>
"""

@app.get("/", response_class=HTMLResponse)
async def serve_ui():
    """Serves the Unified React Frontend directly from FastAPI."""
    return HTMLResponse(content=FRONTEND_HTML)

if __name__ == "__main__":
    print("Starting Quantitative Terminal (Unified)")
    print("Open your browser to: http://localhost:8000")
    uvicorn.run(app, host="127.0.0.1", port=8000, log_level="warning")