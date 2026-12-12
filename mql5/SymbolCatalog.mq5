//+------------------------------------------------------------------+
//| SymbolCatalog.mq5                                                 |
//| Enumerate Market Watch / all symbols; exclude SYMBOL_CUSTOM.      |
//| Writes a status file for the Python adapter to parse.             |
//+------------------------------------------------------------------+
#property copyright "PositionRelay"
#property version   "1.00"
#property script_show_inputs

input string StatusFile = "symbol_catalog_status.txt";

int OnStart()
{
   int handle = FileOpen(StatusFile, FILE_WRITE|FILE_TXT|FILE_ANSI);
   if(handle == INVALID_HANDLE)
   {
      Print("SymbolCatalog: cannot open ", StatusFile, " err=", GetLastError());
      return(1);
   }

   string company = AccountInfoString(ACCOUNT_COMPANY);
   string server  = AccountInfoString(ACCOUNT_SERVER);
   long   login   = AccountInfoInteger(ACCOUNT_LOGIN);

   FileWriteString(handle, "company=" + company + "\n");
   FileWriteString(handle, "server=" + server + "\n");
   FileWriteString(handle, "login=" + IntegerToString(login) + "\n");

   int total = SymbolsTotal(false);
   int written = 0;
   for(int i = 0; i < total; i++)
   {
      string name = SymbolName(i, false);
      if(name == "")
         continue;
      if(SymbolInfoInteger(name, SYMBOL_CUSTOM) != 0)
         continue;
      // Reject path separators / controls for filesystem safety.
      if(StringFind(name, "/") >= 0 || StringFind(name, "\\") >= 0)
         continue;
      FileWriteString(handle, "symbol=" + name + "\n");
      written++;
   }

   FileWriteString(handle, "count=" + IntegerToString(written) + "\n");
   FileWriteString(handle, "ok=" + (written > 0 ? "1" : "0") + "\n");
   FileClose(handle);
   Print("SymbolCatalog: wrote ", written, " symbols company=", company, " server=", server);
   return(written > 0 ? 0 : 1);
}
