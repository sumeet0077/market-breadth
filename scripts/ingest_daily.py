import duckdb
import os
import glob
import shutil
from datetime import datetime, timedelta

# Config
DATA_DIR = "data/raw_bhavcopies"
PARQUET_DIR = "data/parquet"
METRICS_DB = "market.duckdb"

def ingest_single_file(con, daily_file):
    """Ingests a single CSV file into the partitioned Parquet dataset."""
    print(f"Ingesting: {daily_file}")
    
    try:
        # 1. Define Schema
        column_spec = {
            'Symbol': 'VARCHAR',
            'Series': 'VARCHAR',
            'DateStr': 'VARCHAR',
            'PrevClose': 'DOUBLE',
            'Open': 'DOUBLE',
            'High': 'DOUBLE',
            'Low': 'DOUBLE',
            'Last': 'DOUBLE',
            'Close': 'DOUBLE',
            'AvgPrice': 'DOUBLE',
            'Volume': 'BIGINT',
            'Turnover': 'DOUBLE',
            'Trades': 'BIGINT',
            'DelivQty': 'VARCHAR', 
            'DelivPer': 'VARCHAR'
        }

        # 2. Read CSV with Robust Settings
        query_view = f"""
            CREATE OR REPLACE TEMP VIEW daily_source AS 
            SELECT * FROM read_csv('{daily_file}',
                header=True, 
                auto_detect=False, 
                columns={column_spec}, 
                encoding='utf-8',
                ignore_errors=True,
                strict_mode=False
            )
        """
        con.execute(query_view)
        
        # 3. Idempotency Check
        try:
            # Extract date from the file being ingested
            date_check_query = "SELECT DISTINCT strptime(TRIM(DateStr), '%d-%b-%Y') FROM daily_source LIMIT 1"
            ingest_date = con.execute(date_check_query).fetchone()
            
            if ingest_date and ingest_date[0]:
                check_date = ingest_date[0]
                # Log filename date vs internal date
                filename = os.path.basename(daily_file)
                print(f"File: {filename} | Internal Date: {check_date.date()}")
                
                # Check if local master exists and contains this date
                local_master_check = "data/parquet/master_copy.parquet"
                if os.path.exists(local_master_check):
                    count_query = f"SELECT count(*) FROM '{local_master_check}/**/*.parquet' WHERE trade_date = ?"
                    try:
                        existing_count = con.execute(count_query, [check_date]).fetchone()[0]
                        if existing_count > 0:
                            print(f"  --> Data for {check_date.date()} already exists. Skipping.")
                            return
                    except Exception as e:
                        print(f"Warning during idempotency check: {e}. Proceeding.")
        except Exception as e:
             print(f"Skipping idempotency check: {e}")

        # 4. Copy-on-Write Logic
        original_master = "NSE Master parquet/nse_master_adjusted_2014_onwards.parquet"
        local_master = "data/parquet/master_copy.parquet"
        
        if not os.path.exists(local_master):
            print(f"Initializing local copy from {original_master}...")
            if os.path.isdir(original_master):
                 try:
                    shutil.copytree(original_master, local_master)
                 except Exception as e:
                     print(f"Failed to copy master: {e}")
                     return
            else:
                 os.makedirs(os.path.dirname(local_master), exist_ok=True)
                 shutil.copy2(original_master, local_master)
        
        # 5. Append to Local Master Copy
        try:
            from etf_util import register_etf_filter_duckdb, get_etf_exclusion_sql_clause
        except ImportError:
            import sys
            sys.path.append(os.path.dirname(os.path.abspath(__file__)))
            from etf_util import register_etf_filter_duckdb, get_etf_exclusion_sql_clause
        register_etf_filter_duckdb(con)
        etf_clause = get_etf_exclusion_sql_clause("TRIM(Symbol)")

        query_insert = f"""
            COPY (
                SELECT 
                    TRIM(Symbol) as symbol,
                    TRIM(Series) as series,
                    strptime(TRIM(DateStr), '%d-%b-%Y') as trade_date,
                    Open as open,
                    High as high,
                    Low as low,
                    Close as close,
                    Last as last,
                    PrevClose as prev_close,
                    Volume as volume,
                    Turnover as turnover,
                    Trades as trades,
                    TRY_CAST(TRIM(DelivQty) AS DOUBLE) as deliv_qty,
                    TRY_CAST(TRIM(DelivPer) AS DOUBLE) as deliv_pct,
                    NULL as source_url,
                    Close as adjusted_close, -- Default until adjustment logic
                    year(strptime(TRIM(DateStr), '%d-%b-%Y')) as year
                FROM daily_source
                WHERE TRIM(Series) IN ('EQ', 'BE')
                  AND {etf_clause}
            ) TO '{local_master}' (FORMAT PARQUET, PARTITION_BY (year), FILENAME_PATTERN 'daily_{{uuid}}', OVERWRITE_OR_IGNORE 1)
        """
        
        con.execute(query_insert)
        print(f"Successfully appended {daily_file} to {local_master}")
        
        # 6. Automated Corporate Action Detection
        detect_and_register_corporate_actions(con, local_master)
        
    except Exception as e:
        print(f"Ingestion Error for {daily_file}: {e}")
        import traceback
        traceback.print_exc()

def fetch_official_nse_corporate_actions():
    """
    Attempts to fetch official corporate action circulars/registry from NSE API.
    Returns a dict mapping (symbol, ex_date) -> dict of action details.
    """
    import urllib.request
    import json
    official_actions = {}
    url = "https://www.nseindia.com/api/corporates-corporateActions?index=equities"
    headers = {
        'User-Agent': 'Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/122.0.0.0 Safari/537.36',
        'Accept': 'application/json, text/plain, */*',
        'Accept-Language': 'en-US,en;q=0.9',
    }
    try:
        req = urllib.request.Request(url, headers=headers)
        with urllib.request.urlopen(req, timeout=5) as resp:
            data = json.loads(resp.read().decode('utf-8'))
            for item in data:
                sym = item.get('symbol', '').strip().upper()
                ex_date_str = item.get('exDate', '').strip()
                subject = item.get('subject', '')
                if not sym or not ex_date_str or ex_date_str == '-':
                    continue
                try:
                    dt = datetime.strptime(ex_date_str, '%d-%b-%Y').strftime('%Y-%m-%d')
                except Exception:
                    continue
                official_actions[(sym, dt)] = {
                    "symbol": sym,
                    "ex_date": dt,
                    "subject": subject
                }
    except Exception:
        # Fall back cleanly if network is unreachable or blocked
        pass
    return official_actions

def detect_and_register_corporate_actions(con, local_master="data/parquet/master_copy.parquet", ca_path=None, official_actions=None):
    """
    Scans daily_source for large overnight drops (Close / PrevClose <= 0.72)
    and enforces the multi-gate corporate action engine:
    1. Check official corporate action registry / circulars where available.
    2. Triple Fingerprint for standard splits and 1:2 bonus issues:
       - Tight ratio band around (1/ratio)
       - The Open Price check (confirms exchange adjusted base price pre-open)
       - The Intraday Stability check (genuine corporate actions trade calmly; crashes bleed heavily)
       - The Ceiling check (day's high never approached yesterday's unadjusted price)
    Automatically registers newly detected actions in data/corporate_actions.json.
    """
    import json
    if ca_path is None:
        ca_path = os.path.join(os.path.dirname(__file__), "..", "data", "corporate_actions.json")
        if not os.path.exists(ca_path):
            ca_path = "data/corporate_actions.json"
        
    existing_actions = []
    if os.path.exists(ca_path):
        try:
            with open(ca_path, "r") as f:
                existing_actions = json.load(f)
        except Exception:
            existing_actions = []

    existing_keys = {(a['symbol'].strip().upper(), a['ex_date']) for a in existing_actions}
    
    # Ensure ETF filter table is registered
    try:
        from etf_util import register_etf_filter_duckdb, get_etf_exclusion_sql_clause
    except ImportError:
        import sys
        sys.path.append(os.path.dirname(os.path.abspath(__file__)))
        from etf_util import register_etf_filter_duckdb, get_etf_exclusion_sql_clause
    register_etf_filter_duckdb(con)
    etf_clause = get_etf_exclusion_sql_clause("TRIM(Symbol)")

    official_registry = official_actions if official_actions is not None else fetch_official_nse_corporate_actions()

    query = f"""
    WITH daily_candidates AS (
        SELECT 
            TRIM(Symbol) as symbol,
            TRIM(Series) as series,
            strptime(TRIM(DateStr), '%d-%b-%Y')::DATE as trade_date,
            PrevClose as prev_close,
            Open as open,
            High as high,
            Low as low,
            Close as close,
            Volume as volume,
            (Close / NULLIF(PrevClose, 0)) as drop_ratio,
            (Open / NULLIF(PrevClose, 0)) as open_ratio,
            (High / NULLIF(PrevClose, 0)) as high_ratio,
            (abs(Close - Open) / NULLIF(Open, 0)) as intraday_vol
        FROM daily_source
        WHERE TRIM(Series) IN ('EQ', 'BE')
          AND {etf_clause}
          AND PrevClose IS NOT NULL 
          AND PrevClose > 0
          AND (Close / NULLIF(PrevClose, 0)) <= 0.72
    )
    SELECT symbol, trade_date, prev_close, open, high, low, close, volume, drop_ratio, open_ratio, high_ratio, intraday_vol
    FROM daily_candidates
    """
    try:
        candidates = con.execute(query).fetchall()
    except Exception as e:
        print(f"Corporate action detection query error: {e}")
        return

    new_actions = []
    for row in candidates:
        sym, t_date, prev_c, open_c, high_c, low_c, close_c, vol, r, r_open, r_high, intra_vol = row
        sym_clean = sym.strip().upper()
        date_str = str(t_date)
        
        if (sym_clean, date_str) in existing_keys:
            continue
            
        action_type = None
        ratio = None
        desc = None
        
        # Multi-Gate Corporate Action Engine:
        # Gate 1: Check Official Corporate Action Registry / Circulars where available
        official_entry = official_registry.get((sym_clean, date_str))
        if official_entry:
            official_subj = official_entry.get('subject', '').strip()
            subj_upper = official_subj.upper()
            
            # If official action is explicitly non-split/bonus (e.g. Dividend, AGM, Interest), reject immediately
            if any(t in subj_upper for t in ['DIVIDEND', 'AGM', 'INTEREST', 'MEETING', 'BUYBACK']) and not any(t in subj_upper for t in ['SPLIT', 'SUB-DIVISION', 'SUB DIVISION', 'BONUS', 'DEMERGER', 'ARRANGEMENT']):
                print(f"  ℹ️ [OFFICIAL-REJECT] {sym_clean} on {date_str} has official circular '{official_subj}' (non-split/bonus). Rejecting as corporate action.")
                continue
                
            # If official action confirms Split or Bonus, verify price consistency
            if any(t in subj_upper for t in ['SPLIT', 'SUB-DIVISION', 'SUB DIVISION', 'BONUS']):
                is_combined_split_bonus = (
                    any(t in subj_upper for t in ['SPLIT', 'SUB-DIVISION', 'SUB DIVISION'])
                    and 'BONUS' in subj_upper
                )
                act_label = "BONUS" if ("BONUS" in subj_upper and not is_combined_split_bonus and "SPLIT" not in subj_upper and "SUB" not in subj_upper) else "SPLIT"
                if 0.035 <= r <= 0.075 and 0.035 <= r_open <= 0.080 and r_high <= 0.12:
                    action_type, ratio, desc = act_label, 20.0, f"20:1 Stock Split / Bonus (NSE Circular: {official_subj})"
                elif 0.07 <= r <= 0.13 and 0.07 <= r_open <= 0.15 and r_high <= 0.20:
                    action_type, ratio, desc = "SPLIT", 10.0, f"10:1 Stock Split (NSE Circular: {official_subj})"
                elif 0.17 <= r <= 0.23 and 0.17 <= r_open <= 0.25 and r_high <= 0.35:
                    action_type, ratio, desc = "SPLIT", 5.0, f"5:1 Stock Split (NSE Circular: {official_subj})"
                elif 0.23 < r <= 0.28 and 0.23 < r_open <= 0.30 and r_high <= 0.40:
                    action_type, ratio, desc = "SPLIT", 4.0, f"4:1 Stock Split (NSE Circular: {official_subj})"
                elif 0.30 <= r <= 0.36 and 0.30 <= r_open <= 0.38 and r_high <= 0.50:
                    action_type, ratio, desc = "BONUS", 3.0, f"2:1 Bonus Issue (NSE Circular: {official_subj})"
                elif 0.37 <= r <= 0.44 and 0.35 <= r_open <= 0.48 and r_high <= 0.60:
                    action_type, ratio, desc = "SPLIT", 2.5, f"5:2 Stock Split (NSE Circular: {official_subj})"
                elif 0.40 <= r <= 0.60 and 0.40 <= r_open <= 0.60 and r_high <= 0.70:
                    act = "BONUS" if "BONUS" in subj_upper else "SPLIT"
                    desc_str = f"1:1 Bonus Issue (NSE Circular: {official_subj})" if "BONUS" in subj_upper else f"2:1 Stock Split (NSE Circular: {official_subj})"
                    action_type, ratio, desc = act, 2.0, desc_str
                elif 0.63 <= r <= 0.70 and 0.63 <= r_open <= 0.70 and r_high <= 0.75:
                    action_type, ratio, desc = "BONUS", 1.5, f"1:2 Bonus Issue (NSE Circular: {official_subj})"
                elif is_combined_split_bonus and r_open <= 0.75 and r_high <= 0.80 and intra_vol <= 0.25 and open_c > 0:
                    implied_ratio = round(prev_c / open_c, 4)
                    if implied_ratio > 1.25:
                        action_type, ratio, desc = "SPLIT", implied_ratio, f"Combined Split & Bonus (NSE Circular: {official_subj})"
            elif any(t in subj_upper for t in ['DEMERGER', 'ARRANGEMENT', 'SPIN-OFF', 'SPIN OFF', 'CAPITAL REDUCTION']):
                if r_open <= 0.75 and r_high <= 0.80 and intra_vol <= 0.25 and open_c > 0:
                    demerger_ratio = round(prev_c / open_c, 4)
                    if demerger_ratio > 1.25:
                        action_type, ratio, desc = "SPLIT", demerger_ratio, f"Demerger / Reorganization (NSE Circular: {official_subj})"
        
        # Gate 2: Local Multi-Gate Heuristic (Triple Fingerprint) if not already classified by official circular
        if not action_type:
            # 20:1 Combined Split + Bonus (ratio 20.0, expected 0.05)
            if 0.038 <= r <= 0.068 and 0.038 <= r_open <= 0.068 and r_high <= 0.10 and intra_vol <= 0.25:
                action_type, ratio, desc = "SPLIT", 20.0, "20:1 Stock Split / Bonus (auto-detected)"
            # 10:1 Stock Split (ratio 10.0, expected 0.10)
            elif 0.07 <= r <= 0.13 and 0.07 <= r_open <= 0.13 and r_high <= 0.18 and intra_vol <= 0.20:
                action_type, ratio, desc = "SPLIT", 10.0, "10:1 Stock Split (auto-detected)"
            # 5:1 Stock Split (ratio 5.0, expected 0.20)
            elif 0.16 <= r <= 0.24 and 0.16 <= r_open <= 0.24 and r_high <= 0.32 and intra_vol <= 0.18:
                action_type, ratio, desc = "SPLIT", 5.0, "5:1 Stock Split (auto-detected)"
            # 4:1 Stock Split (ratio 4.0, expected 0.25)
            elif 0.21 <= r <= 0.29 and 0.21 <= r_open <= 0.29 and r_high <= 0.36 and intra_vol <= 0.15:
                action_type, ratio, desc = "SPLIT", 4.0, "4:1 Stock Split (auto-detected)"
            # 2:1 Bonus Issue (ratio 3.0, expected 0.333)
            elif 0.29 <= r <= 0.37 and 0.29 <= r_open <= 0.37 and r_high <= 0.46 and intra_vol <= 0.15:
                action_type, ratio, desc = "BONUS", 3.0, "2:1 Bonus Issue (auto-detected)"
            # 5:2 Stock Split (ratio 2.5, expected 0.40)
            elif 0.35 <= r <= 0.44 and 0.35 <= r_open <= 0.45 and r_high <= 0.55 and intra_vol <= 0.15:
                action_type, ratio, desc = "SPLIT", 2.5, "5:2 Stock Split (auto-detected)"
            # 2:1 Stock Split / 1:1 Bonus (ratio 2.0, expected 0.50)
            elif 0.42 <= r <= 0.58 and 0.42 <= r_open <= 0.58 and r_high <= 0.66 and intra_vol <= 0.15:
                action_type, ratio, desc = "SPLIT", 2.0, "2:1 Stock Split (auto-detected)"
            # 1:2 Bonus Issue (ratio 1.5, expected 0.6667) - STRICT TRIPLE FINGERPRINT:
            elif (0.645 <= r <= 0.685 and 
                  0.645 <= r_open <= 0.685 and 
                  intra_vol <= 0.04 and 
                  r_high <= 0.72):
                action_type, ratio, desc = "BONUS", 1.5, "1:2 Bonus Issue (auto-detected)"
            # Non-standard / Demerger Corporate Action (exchange base price adjusted pre-open):
            elif (0.02 <= r_open <= 0.72 and 
                  r_high <= 0.75 and 
                  (intra_vol <= 0.15 or (r_open <= 0.25 and r_high <= 0.35 and intra_vol <= 0.25)) and 
                  open_c > 0):
                calc_ratio = round(prev_c / open_c, 4)
                if calc_ratio >= 1.35:
                    action_type, ratio, desc = "SPLIT", calc_ratio, "Demerger / Reorganization (auto-detected)"
            
        if action_type and ratio:
            new_record = {
                "symbol": sym_clean,
                "ex_date": date_str,
                "action": action_type,
                "ratio": ratio,
                "description": desc
            }
            existing_actions.append(new_record)
            existing_keys.add((sym_clean, date_str))
            new_actions.append(new_record)
            print(f"  🔍 [AUTO-DETECT] Detected corporate action for {sym_clean}: {action_type} {ratio}x on {date_str} (drop ratio: {r:.3f}, open: {r_open:.3f}, intra: {intra_vol*100:.1f}%)")
        elif (sym_clean, date_str) not in existing_keys and r <= 0.72:
            print(f"  ℹ️ [SPLIT-REJECTED] Rejected candidate {sym_clean} on {date_str}: drop={r:.3f}, open={r_open:.3f}, high={r_high:.3f}, intra={intra_vol*100:.1f}%. Not an adjusted corporate action.")

    if new_actions:
        existing_actions.sort(key=lambda x: (x.get('ex_date', ''), x.get('symbol', '')))
        with open(ca_path, "w") as f:
            json.dump(existing_actions, f, indent=2)
        print(f"  📝 Saved {len(new_actions)} newly detected corporate action(s) to {ca_path}")

def ingest_daily(daily_file=None):
    """
    Ingests one or all CSV files into the partitioned Parquet dataset.
    If no file is provided, it processes ALL available files in chronological order 
    (relying on idempotency to skip existing ones).
    """
    print("Starting Daily Ingestion...")

    # Automated daily sync of ETF registry from NSE archives
    try:
        from etf_util import sync_etfs_from_nse
    except ImportError:
        import sys
        sys.path.append(os.path.dirname(os.path.abspath(__file__)))
        from etf_util import sync_etfs_from_nse
    sync_etfs_from_nse(daily_file=daily_file)

    con = duckdb.connect(METRICS_DB)
    
    try:
        if daily_file:
            ingest_single_file(con, daily_file)
        else:
            list_of_files = glob.glob(f'{DATA_DIR}/*.csv') 
            if not list_of_files:
                print("No CSV files found.")
                return
            
            # Sort files by modification time (oldest to newest) to process chronologically
            list_of_files.sort(key=os.path.getctime)
            
            print(f"Found {len(list_of_files)} CSV files. Processing sequentially...")
            for f in list_of_files:
                ingest_single_file(con, f)
                
    finally:
        con.close()

if __name__ == "__main__":
    import sys
    if len(sys.argv) > 1:
        ingest_daily(sys.argv[1])
    else:
        ingest_daily()
