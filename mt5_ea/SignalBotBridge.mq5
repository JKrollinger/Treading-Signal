//+------------------------------------------------------------------+
//| SignalBotBridge.mq5                                               |
//| Reads order requests written by Signal Bot (Telegram confirm      |
//| button) from  <Common>\Files\signalbot\orders.csv, validates them |
//| and writes the outcome to results.csv. A heartbeat.txt timestamp  |
//| tells the bot the EA is alive.                                    |
//|                                                                   |
//| THE ORDER-SENDING LINE IS INTENTIONALLY NOT INCLUDED. Find the    |
//| block marked  >>> ADD ORDER CODE HERE <<<  in HandleRequest() and |
//| add it yourself (see CTrade::Buy in the MQL5 reference). Until    |
//| then, and while InpDryRun = true, the EA only validates requests  |
//| and reports what it WOULD do.                                     |
//|                                                                   |
//| SELL requests (the bot writes them when TREND_SIDES is short or   |
//| both) are validated the same way. Their order line is left out    |
//| too: see  >>> ADD SELL ORDER CODE HERE <<<  (CTrade::Sell). Until |
//| you add it a sell is checked and turned down, never sent.         |
//|                                                                   |
//| Install: MetaEditor > File > Open this file > Compile (F7), then  |
//| drag "SignalBotBridge" from Navigator > Expert Advisors onto any   |
//| chart, tick "Allow Algo Trading" in its settings and press the    |
//| AutoTrading button. Use a DEMO account first.                     |
//+------------------------------------------------------------------+
#property copyright "Signal Bot"
#property version   "1.11"
#property strict

#include <Trade\Trade.mqh>
CTrade trade;

input int    InpMaxPositions  = 3;      // max open positions in total
input int    InpMaxPerSymbol  = 1;      // max open positions in one symbol (1 = one at a time; the bot's MAX_OPEN_SIGNALS)
input int    InpMaxAgeMinutes = 15;     // ignore requests older than this
input int    InpPollSeconds   = 5;      // how often to read orders.csv
input ulong  InpMagic         = 20261022; // magic number for orders of this EA
input bool   InpDryRun        = true;   // true = validate and report only, never trade
input double InpMaxLots       = 1.0;    // hard cap on lot size per request

string g_dir       = "signalbot";
string g_orders    = "signalbot\\orders.csv";
string g_results   = "signalbot\\results.csv";
string g_processed = "signalbot\\processed.txt";
string g_heartbeat = "signalbot\\heartbeat.txt";
string g_halt      = "signalbot\\halt.txt";      // "1" = the bot's stop switch is on

//+------------------------------------------------------------------+
int OnInit()
  {
   FolderCreate(g_dir, FILE_COMMON);
   EventSetTimer(InpPollSeconds);
   WriteHeartbeat();
   Print("SignalBotBridge started. DryRun=", InpDryRun, " folder=", TerminalInfoString(TERMINAL_COMMONDATA_PATH), "\\Files\\", g_dir);
   return(INIT_SUCCEEDED);
  }

void OnDeinit(const int reason) { EventKillTimer(); }

void OnTimer()
  {
   WriteHeartbeat();
   ProcessOrders();
  }

//+------------------------------------------------------------------+
//| Heartbeat: the bot warns if this file stops updating               |
//+------------------------------------------------------------------+
void WriteHeartbeat()
  {
   int h = FileOpen(g_heartbeat, FILE_WRITE|FILE_TXT|FILE_ANSI|FILE_COMMON);
   if(h == INVALID_HANDLE) return;
   FileWriteString(h, TimeToString(TimeGMT(), TIME_DATE|TIME_SECONDS) + "\n");
   FileClose(h);
  }

//+------------------------------------------------------------------+
//| processed.txt keeps the ids already handled (one per line)        |
//+------------------------------------------------------------------+
bool IsProcessed(string id)
  {
   int h = FileOpen(g_processed, FILE_READ|FILE_TXT|FILE_ANSI|FILE_COMMON|FILE_SHARE_READ|FILE_SHARE_WRITE);
   if(h == INVALID_HANDLE) return(false);
   bool found = false;
   while(!FileIsEnding(h))
     {
      string line = FileReadString(h);
      StringTrimRight(line); StringTrimLeft(line);
      if(line == id) { found = true; break; }
     }
   FileClose(h);
   return(found);
  }

void MarkProcessed(string id)
  {
   int h = FileOpen(g_processed, FILE_READ|FILE_WRITE|FILE_TXT|FILE_ANSI|FILE_COMMON|FILE_SHARE_READ|FILE_SHARE_WRITE);
   if(h == INVALID_HANDLE) return;
   FileSeek(h, 0, SEEK_END);
   FileWriteString(h, id + "\n");
   FileClose(h);
  }

//+------------------------------------------------------------------+
//| results.csv: id,processed_utc,status,ticket,price,lots,message    |
//+------------------------------------------------------------------+
void WriteResult(string id, string status, ulong ticket, double price, double lots, string msg)
  {
   bool newFile = !FileIsExist(g_results, FILE_COMMON);
   int h = FileOpen(g_results, FILE_READ|FILE_WRITE|FILE_TXT|FILE_ANSI|FILE_COMMON|FILE_SHARE_READ|FILE_SHARE_WRITE);
   if(h == INVALID_HANDLE) { Print("cannot open results file: ", GetLastError()); return; }
   FileSeek(h, 0, SEEK_END);
   if(newFile) FileWriteString(h, "id,processed_utc,status,ticket,price,lots,message\n");
   StringReplace(msg, ",", ";");
   FileWriteString(h, id + "," + TimeToString(TimeGMT(), TIME_DATE|TIME_SECONDS) + "," + status + "," +
                   IntegerToString((long)ticket) + "," + DoubleToString(price, 5) + "," +
                   DoubleToString(lots, 2) + "," + msg + "\n");
   FileClose(h);
   Print("result ", id, " ", status, " ", msg);
  }

//+------------------------------------------------------------------+
//| orders.csv: id,created_utc,symbol,side,lots,sl,tp,entry_ref,comment|
//+------------------------------------------------------------------+
void ProcessOrders()
  {
   if(!FileIsExist(g_orders, FILE_COMMON)) return;
   int h = FileOpen(g_orders, FILE_READ|FILE_TXT|FILE_ANSI|FILE_COMMON|FILE_SHARE_READ|FILE_SHARE_WRITE);
   if(h == INVALID_HANDLE) return;
   while(!FileIsEnding(h))
     {
      string line = FileReadString(h);
      if(StringLen(line) < 10) continue;
      string parts[];
      int n = StringSplit(line, ',', parts);
      if(n < 8 || parts[0] == "id") continue;
      string id = parts[0];
      if(IsProcessed(id)) continue;
      HandleRequest(id, parts[1], parts[2], parts[3], StringToDouble(parts[4]),
                    StringToDouble(parts[5]), StringToDouble(parts[6]), StringToDouble(parts[7]));
      MarkProcessed(id);
     }
   FileClose(h);
  }

//+------------------------------------------------------------------+
//| Stop switch: the bot writes "1" to halt.txt while new orders are   |
//| stopped (dashboard button or a risk limit). No file = not stopped. |
//+------------------------------------------------------------------+
bool IsHalted()
  {
   if(!FileIsExist(g_halt, FILE_COMMON)) return(false);
   int h = FileOpen(g_halt, FILE_READ|FILE_TXT|FILE_ANSI|FILE_COMMON|FILE_SHARE_READ|FILE_SHARE_WRITE);
   if(h == INVALID_HANDLE) return(true);               // unreadable: refuse rather than guess
   string line = FileReadString(h);
   FileClose(h);
   StringTrimRight(line); StringTrimLeft(line);
   return(line == "1");
  }

int PositionsIn(string symbol)
  {
   int n = 0;
   for(int i = PositionsTotal() - 1; i >= 0; i--)
     {
      ulong ticket = PositionGetTicket(i);
      if(ticket > 0 && PositionGetString(POSITION_SYMBOL) == symbol) n++;
     }
   return(n);
  }

//+------------------------------------------------------------------+
void HandleRequest(string id, string createdUtc, string symbol, string side,
                   double lots, double sl, double tp, double entryRef)
  {
   if(IsHalted())
     { WriteResult(id, "REJECTED", 0, 0, lots, "stopped by the bot's stop switch"); return; }
   datetime created = StringToTime(createdUtc);          // "YYYY.MM.DD HH:MM:SS" written as UTC
   if(created > 0 && TimeGMT() - created > InpMaxAgeMinutes * 60)
     { WriteResult(id, "EXPIRED", 0, 0, lots, "request older than " + IntegerToString(InpMaxAgeMinutes) + " min"); return; }
   bool isSell = (side == "SELL");
   if(side != "BUY" && !isSell)
     { WriteResult(id, "REJECTED", 0, 0, lots, "unknown side: only BUY and SELL are read"); return; }
   // the stop belongs on the losing side of the entry and the target on the winning side
   if(sl > 0 && entryRef > 0 && (isSell ? sl <= entryRef : sl >= entryRef))
     { WriteResult(id, "REJECTED", 0, 0, lots, isSell ? "a SELL needs its stop above the entry" : "a BUY needs its stop below the entry"); return; }
   if(tp > 0 && entryRef > 0 && (isSell ? tp >= entryRef : tp <= entryRef))
     { WriteResult(id, "REJECTED", 0, 0, lots, isSell ? "a SELL needs its target below the entry" : "a BUY needs its target above the entry"); return; }
   if(!SymbolSelect(symbol, true))
     { WriteResult(id, "REJECTED", 0, 0, lots, "symbol not found at this broker"); return; }
   if(PositionsTotal() >= InpMaxPositions)
     { WriteResult(id, "REJECTED", 0, 0, lots, "max open positions reached"); return; }
   if(PositionsIn(symbol) >= MathMax(InpMaxPerSymbol, 1))
     { WriteResult(id, "REJECTED", 0, 0, lots, (InpMaxPerSymbol <= 1 ? "position already open in " : "max positions open in ") + symbol); return; }

   // normalise the lot size to the broker's rules and the hard cap
   double vmin  = SymbolInfoDouble(symbol, SYMBOL_VOLUME_MIN);
   double vmax  = MathMin(SymbolInfoDouble(symbol, SYMBOL_VOLUME_MAX), InpMaxLots);
   double vstep = SymbolInfoDouble(symbol, SYMBOL_VOLUME_STEP);
   lots = MathFloor(lots / vstep + 0.0000001) * vstep;
   if(lots < vmin) lots = vmin;
   if(lots > vmax) lots = vmax;

   // stops: at least the broker's minimum distance from the current price
   int    digits  = (int)SymbolInfoInteger(symbol, SYMBOL_DIGITS);
   double point   = SymbolInfoDouble(symbol, SYMBOL_POINT);
   double ask     = SymbolInfoDouble(symbol, SYMBOL_ASK);
   double bid     = SymbolInfoDouble(symbol, SYMBOL_BID);
   double minDist = (double)SymbolInfoInteger(symbol, SYMBOL_TRADE_STOPS_LEVEL) * point;
   if(ask <= 0 || (isSell && bid <= 0)) { WriteResult(id, "REJECTED", 0, 0, lots, "no price (market closed?)"); return; }
   double quote   = isSell ? bid : ask;               // a buy is filled at the ask, a sell at the bid
   if(isSell)
     {
      // a sell is closed at the ask: the stop at least the minimum distance above it, the target below it
      if(sl > 0 && sl - ask < minDist) sl = ask + minDist;
      if(tp > 0 && ask - tp < minDist) tp = ask - minDist;
     }
   else
     {
      if(sl > 0 && ask - sl < minDist) sl = ask - minDist;
      if(tp > 0 && tp - ask < minDist) tp = ask + minDist;
     }
   sl = NormalizeDouble(sl, digits);
   tp = NormalizeDouble(tp, digits);
   if(sl <= 0) { WriteResult(id, "REJECTED", 0, quote, lots, "a stop loss is required"); return; }

   if(!TerminalInfoInteger(TERMINAL_TRADE_ALLOWED) || !MQLInfoInteger(MQL_TRADE_ALLOWED))
     { WriteResult(id, "REJECTED", 0, quote, lots, "AutoTrading or Allow Algo Trading is off"); return; }

   string plan = (isSell ? "SELL " : "BUY ") + symbol + " " + DoubleToString(lots, 2) + " lots SL " + DoubleToString(sl, digits) + " TP " + DoubleToString(tp, digits);
   if(InpDryRun)
     { WriteResult(id, "DRYRUN", 0, quote, lots, "validated: " + plan + " (set InpDryRun=false after adding the order code)"); return; }

   if(isSell)
     {
      // >>> ADD SELL ORDER CODE HERE <<<
      // The SELL order line is intentionally not included. To let the EA open sells, do here what
      // the BUY block below does, with CTrade::Sell (see the MQL5 reference), and report the
      // outcome with WriteResult the same way (FILLED or FAILED). Until then a sell request is
      // checked and turned down right here, so that a SELL can never reach the BUY line below.
      WriteResult(id, "REJECTED", 0, quote, lots, "checked but not sent: the EA has no SELL order line yet (" + plan + ")");
      return;
      // >>> END SELL <<<
     }

   // >>> ADD ORDER CODE HERE <<<
   // Send a market BUY for `symbol` with volume `lots`, stop loss `sl`, take profit `tp`
   // and magic number InpMagic (the MQL5 reference documents CTrade::Buy for this).
   // Set `sent` to the call's result, `ticket` to the resulting order/position ticket and
   // `price` to the fill price, or put the error text into `err`.
   trade.SetExpertMagicNumber(InpMagic);
   trade.SetDeviationInPoints(20);
   bool   sent   = trade.Buy(lots, symbol, 0.0, sl, tp, "signalbot " + id);
   uint   rc     = trade.ResultRetcode();
   if(sent && rc != TRADE_RETCODE_DONE && rc != TRADE_RETCODE_PLACED && rc != TRADE_RETCODE_DONE_PARTIAL)
      sent = false;
   ulong  ticket = sent ? trade.ResultOrder() : 0;
   double price  = sent ? trade.ResultPrice() : ask;
   string err    = "retcode " + IntegerToString(rc) + " " + trade.ResultRetcodeDescription();
   // >>> END <<<

   if(sent) WriteResult(id, "FILLED", ticket, price, lots, plan);
   else     WriteResult(id, "FAILED", 0, price, lots, err);
  }
//+------------------------------------------------------------------+
