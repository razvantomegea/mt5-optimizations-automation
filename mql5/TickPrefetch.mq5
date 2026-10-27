//+------------------------------------------------------------------+
//| TickPrefetch.mq5                                                  |
//| Force MT5 to download tick history into the terminal cache        |
//| before Strategy Tester Model=4 (every tick based on real ticks).  |
//+------------------------------------------------------------------+
#property copyright "PositionRelay"
#property version   "1.00"
#property script_show_inputs
#property strict

input string Symbols    = "EURUSD";           // Comma-separated symbols
input string FromDate   = "2014.01.01";       // Inclusive YYYY.MM.DD
input string ToDate     = "2026.01.01";       // Inclusive YYYY.MM.DD
input string StatusFile = "tick_prefetch_status.txt";

#define MAX_CHUNK_RETRIES 30
#define RETRY_SLEEP_MS    2000

//+------------------------------------------------------------------+
datetime ParseYmd(const string raw)
  {
   string s = raw;
   StringReplace(s, "-", ".");
   string parts[];
   int n = StringSplit(s, '.', parts);
   if(n < 3)
      return 0;
   int year  = (int)StringToInteger(parts[0]);
   int month = (int)StringToInteger(parts[1]);
   int day   = (int)StringToInteger(parts[2]);
   if(year < 1970 || month < 1 || month > 12 || day < 1 || day > 31)
      return 0;
   return StringToTime(StringFormat("%04d.%02d.%02d 00:00", year, month, day));
  }

//+------------------------------------------------------------------+
datetime AddMonths(datetime t, const int months)
  {
   MqlDateTime dt;
   TimeToStruct(t, dt);
   int total = dt.year * 12 + (dt.mon - 1) + months;
   dt.year = total / 12;
   dt.mon  = (total % 12) + 1;
   // Clamp day for shorter months (e.g. 31 Jan + 1 month).
   int dim = 31;
   if(dt.mon == 2)
      dim = ((dt.year % 4 == 0 && dt.year % 100 != 0) || (dt.year % 400 == 0)) ? 29 : 28;
   else if(dt.mon == 4 || dt.mon == 6 || dt.mon == 9 || dt.mon == 11)
      dim = 30;
   if(dt.day > dim)
      dt.day = dim;
   dt.hour = 0;
   dt.min  = 0;
   dt.sec  = 0;
   return StructToTime(dt);
  }

//+------------------------------------------------------------------+
int SplitSymbols(const string raw, string &out[])
  {
   string parts[];
   int n = StringSplit(raw, ',', parts);
   ArrayResize(out, 0);
   for(int i = 0; i < n; i++)
     {
      string s = parts[i];
      StringTrimLeft(s);
      StringTrimRight(s);
      if(StringLen(s) == 0)
         continue;
      int m = ArraySize(out);
      ArrayResize(out, m + 1);
      out[m] = s;
     }
   return ArraySize(out);
  }

//+------------------------------------------------------------------+
bool FetchSymbolRange(const string symbol, const datetime from_t, const datetime to_t,
                      long &tick_count, datetime &first_tick)
  {
   tick_count = 0;
   first_tick = 0;
   if(!SymbolSelect(symbol, true))
     {
      Print("TickPrefetch: SymbolSelect failed for ", symbol, " err=", GetLastError());
      return false;
     }

   datetime cursor = from_t;
   // Inclusive end-of-day for ToDate.
   datetime end_t = to_t + 24 * 60 * 60 - 1;
   while(cursor <= end_t)
     {
      datetime chunk_end = AddMonths(cursor, 1) - 1;
      if(chunk_end > end_t)
         chunk_end = end_t;
      ulong from_msc = (ulong)cursor * 1000;
      ulong to_msc   = (ulong)chunk_end * 1000 + 999;

      bool chunk_ok = false;
      for(int attempt = 1; attempt <= MAX_CHUNK_RETRIES; attempt++)
        {
         MqlTick ticks[];
         ResetLastError();
         int copied = CopyTicksRange(symbol, ticks, COPY_TICKS_ALL, from_msc, to_msc);
         int err = GetLastError();
         if(copied > 0)
           {
            tick_count += copied;
            if(first_tick == 0)
               first_tick = (datetime)(ticks[0].time_msc / 1000);
            chunk_ok = true;
            ArrayFree(ticks);
            break;
           }
         ArrayFree(ticks);
         // Empty range (weekend / no quotes) is fine once the server answered.
         if(copied == 0 && err == 0)
           {
            chunk_ok = true;
            break;
           }
         // Still syncing from the broker — wait and retry this chunk.
         Print("TickPrefetch: ", symbol, " ",
               TimeToString(cursor, TIME_DATE), "..",
               TimeToString(chunk_end, TIME_DATE),
               " attempt ", attempt, "/", MAX_CHUNK_RETRIES,
               " copied=", copied, " err=", err);
         Sleep(RETRY_SLEEP_MS);
        }
      if(!chunk_ok)
        {
         Print("TickPrefetch: giving up on ", symbol, " chunk starting ",
               TimeToString(cursor, TIME_DATE));
         return false;
        }
      cursor = AddMonths(cursor, 1);
     }
   return true;
  }

//+------------------------------------------------------------------+
void OnStart()
  {
   datetime from_t = ParseYmd(FromDate);
   datetime to_t   = ParseYmd(ToDate);
   string symbols[];
   int n = SplitSymbols(Symbols, symbols);

   FileDelete(StatusFile);
   int fh = FileOpen(StatusFile, FILE_WRITE | FILE_TXT | FILE_ANSI);
   if(fh == INVALID_HANDLE)
     {
      Print("TickPrefetch: cannot open status file ", StatusFile, " err=", GetLastError());
      TerminalClose(0);
      return;
     }
   FileWriteString(fh, "# tick_prefetch status\n");
   FileWriteString(fh, StringFormat("from=%s\n", FromDate));
   FileWriteString(fh, StringFormat("to=%s\n", ToDate));

   if(from_t <= 0 || to_t <= 0 || from_t > to_t || n <= 0)
     {
      FileWriteString(fh, "ok=0\n");
      FileWriteString(fh, "error=bad_inputs\n");
      FileClose(fh);
      Print("TickPrefetch: bad inputs from=", FromDate, " to=", ToDate, " symbols=", Symbols);
      TerminalClose(0);
      return;
     }

   int ok_count = 0;
   for(int i = 0; i < n; i++)
     {
      string sym = symbols[i];
      long ticks = 0;
      datetime first_tick = 0;
      bool ok = FetchSymbolRange(sym, from_t, to_t, ticks, first_tick);
      if(ok)
         ok_count++;
      string first_s = (first_tick > 0) ? TimeToString(first_tick, TIME_DATE | TIME_SECONDS) : "";
      FileWriteString(fh, StringFormat("symbol=%s ok=%d ticks=%s first=%s\n",
                                       sym, ok ? 1 : 0, IntegerToString(ticks), first_s));
      Print("TickPrefetch: ", sym, " ok=", ok, " ticks=", ticks);
     }

   FileWriteString(fh, StringFormat("ok=%d\n", (ok_count == n) ? 1 : 0));
   FileWriteString(fh, StringFormat("symbols_ok=%d\n", ok_count));
   FileWriteString(fh, StringFormat("symbols_total=%d\n", n));
   FileClose(fh);
   Print("TickPrefetch: done ok=", ok_count, "/", n);
   TerminalClose(0);
  }
//+------------------------------------------------------------------+
