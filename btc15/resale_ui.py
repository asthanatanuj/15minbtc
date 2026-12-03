"""Two/three-minute direction cards with read-only details on demand."""
from datetime import datetime
import json
from pathlib import Path
import queue
import threading
import tkinter as tk
from tkinter import ttk
import time
from .direction_view import DirectionReader, fresh

BG,PANEL,FG,MUTED,GREEN,RED,AMBER='#0b131d','#142130','#eff5fc','#9bb0c7','#58e1bb','#ff7189','#ffc87a'

def clock(value):
    return datetime.fromtimestamp(value).astimezone().strftime('%H:%M:%S')

class ResaleTab(tk.Frame):
    def __init__(self,parent,root,stop,*,demo=False):
        super().__init__(parent,bg=BG,padx=24,pady=16)
        self.stop,self.results,self.snapshot=stop,queue.Queue(maxsize=1),None
        self.details_window=None
        self.label('CONTRACT PRICE OUTLOOK',21,FG).pack(anchor='w')
        self.label('Will the selling bid rise, fall or stay flat? Refreshed every 5 seconds.',11).pack(anchor='w',pady=(2,8))
        self.label('Experimental estimates - price direction does not guarantee profit',10,AMBER).pack(anchor='w')
        self.health=self.label('Waiting for fresh inputs...',10);self.health.pack(anchor='w',pady=(8,2))
        self.market=self.label('',11,FG);self.market.pack(anchor='w',pady=(0,8))
        chooser=tk.Frame(self,bg=BG);chooser.pack(fill='x',pady=8)
        self.label('View contract:',11,parent=chooser).pack(side='left')
        self.side=tk.StringVar(value='YES')
        ttk.Combobox(chooser,textvariable=self.side,values=('YES','NO'),state='readonly',width=8).pack(side='left',padx=8)
        tk.Button(chooser,text='Details & model results',command=self.show_details,bg='#24374b',fg=FG,relief='flat',padx=12,pady=6).pack(side='right')
        cards=tk.Frame(self,bg=BG);cards.pack(fill='x',pady=10);self.cards={}
        for horizon in (120,180):
            frame=tk.Frame(cards,bg=PANEL,padx=20,pady=16);frame.pack(side='left',fill='both',expand=True,padx=(0,12))
            self.label(f'NEXT {horizon//60} MINUTES',11,parent=frame).pack(anchor='w')
            arrow=self.label('WAITING',28,FG,parent=frame);arrow.pack(anchor='w',pady=8)
            probability=self.label('No current estimate',12,parent=frame);probability.pack(anchor='w')
            evidence=self.label('',10,AMBER,parent=frame,wraplength=400,justify='left');evidence.pack(anchor='w',pady=(10,0))
            self.cards[horizon]=(arrow,probability,evidence)
        self.quote=self.label('No fresh quote',11);self.quote.pack(anchor='w',pady=6)
        self.label('UP / DOWN describes the selected contract resale bid, not Bitcoin settlement.\nPercentages are estimates, not guaranteed accuracy. Details shows both outcomes, all probabilities,\nmovement estimates, approximate costs and the complete training report.',10,wraplength=960,justify='left').pack(anchor='w',pady=8)
        if not demo:
            threading.Thread(target=self.work,args=(Path(root),),daemon=True,name='btc15-direction-view').start()
        self.after(250,self.render)

    def label(self,text,size,color=MUTED,*,parent=None,**kwargs):
        parent=self if parent is None else parent
        return tk.Label(parent,text=text,font=('Segoe UI',size),bg=parent.cget('bg'),fg=color,**kwargs)

    def work(self,root):
        reader=None
        try:
            reader=DirectionReader(root)
            while not self.stop.is_set():
                try:
                    value=reader.read()
                except Exception as exc:
                    value=dict(error=str(exc))
                try:
                    self.results.get_nowait()
                except queue.Empty:
                    pass
                self.results.put_nowait(value);self.stop.wait(5)
        except Exception as exc:
            self.results.put_nowait(dict(error=str(exc)))
        finally:
            if reader:
                reader.close()

    def show_details(self):
        if self.details_window and self.details_window.winfo_exists():
            self.details_window.lift();return
        window=tk.Toplevel(self);window.title('BTC15 direction - forecast details');window.geometry('980x650');self.details_window=window
        tk.Label(window,text='Read-only snapshot - close and reopen for updated details',font=('Segoe UI',11)).pack(anchor='w',padx=12,pady=8)
        text=tk.Text(window,wrap='none',font=('Consolas',10));text.pack(side='left',fill='both',expand=True)
        scrollbar=ttk.Scrollbar(window,command=text.yview);scrollbar.pack(side='right',fill='y');text.configure(yscrollcommand=scrollbar.set)
        lines=['PRICE FORECAST DETAILS','Point estimates are separate from direction scores; neither proves profitability.','']
        for row in (self.snapshot or {}).get('outcomes',[]):
            title=f"{row['side'].upper()} / {row['horizon']//60} minutes"
            if row.get('unavailable'):
                lines.append(title+': too near expiry');continue
            p=row['probabilities'];net=row['estimated_net']
            lines.extend([title+f"  UP {p['UP']:.1%} | DOWN {p['DOWN']:.1%} | FLAT {p['FLAT']:.1%}",
                f"  Current bid {row['current_bid']*100:.2f}c | ask {row['current_ask']*100:.2f}c",
                f"  Expected bid {row['predicted_bid']*100:.2f}c | change {row['change_cents']:+.2f}c",
                '  Approximate $10 net after costs: '+('unavailable / uneconomical' if net is None else f'${net:+.2f}'),''])
        lines+=['Net assumes Gold commission, 1c exchange fee/contract/leg and 1c slippage/leg.',
                'Executable size and fills are unknown. Direction and mean movement can disagree.',
                '\nFULL INPUTS AND TRAINING REPORT\n',json.dumps(self.snapshot or {'status':'Waiting for inputs'},indent=2,ensure_ascii=False)]
        text.insert('1.0','\n'.join(lines));text.configure(state='disabled')

    def render(self):
        if self.stop.is_set():
            return
        try:
            self.snapshot=self.results.get_nowait()
        except queue.Empty:
            pass
        snapshot=self.snapshot;now=time.time();active=fresh(snapshot,now)
        self.health.configure(text=(f"Updated {clock(snapshot['decision_at'])} - quote age {now-snapshot['quote_at']:.0f}s" if active else snapshot.get('error','Forecast stale - waiting for fresh inputs') if snapshot else 'Waiting for fresh inputs...'),fg=MUTED if active else AMBER)
        for horizon,(arrow,probability,evidence) in self.cards.items():
            row=next((r for r in (snapshot or {}).get('outcomes',[]) if r['side']==self.side.get().lower() and r['horizon']==horizon),None)
            if not active or row is None or row.get('unavailable'):
                arrow.configure(text='TOO NEAR EXPIRY' if row and row.get('unavailable') else 'WAITING',fg=MUTED)
                probability.configure(text='No current estimate');evidence.configure(text='');continue
            arrow.configure(text=row['direction'],fg=GREEN if row['direction']=='UP' else RED if row['direction']=='DOWN' else MUTED)
            probability.configure(text=f"Model score: {row['probability']:.0%} {row['direction'].lower()}")
            test=row['test'];best=max(test['majority_baseline_accuracy'],test['momentum_baseline_accuracy'])
            high=test.get('above_80_accuracy')
            evidence.configure(text=f"Historical accuracy {test['accuracy']:.0%} - baseline {best:.0%}\n"+
                (f"80%+ scores were only {high:.0%} correct\n" if high is not None else '')+
                ('No demonstrated advantage over baseline' if test['accuracy']<=best else 'Not forward validated; scores can overstate confidence'))
        if active:
            self.market.configure(text=snapshot['ticker'])
            row=next((r for r in snapshot['outcomes'] if r['side']==self.side.get().lower() and not r.get('unavailable')),None)
            if row:
                self.quote.configure(text=f"{self.side.get()} now: sell bid {100*row['current_bid']:.2f}c - buy ask {100*row['current_ask']:.2f}c - expires {clock(snapshot['close_time'])}")
        else:
            self.quote.configure(text='No actionable current quote')
        self.after(1000,self.render)

def main():
    root=tk.Tk();root.title('BTC15 - 2 and 3 minute outlook (read-only companion)');root.geometry('1040x680');root.minsize(950,650);root.configure(bg=BG)
    stop=threading.Event();style=ttk.Style(root);style.theme_use('clam')
    pages=ttk.Notebook(root);pages.pack(fill='both',expand=True)
    pages.add(ResaleTab(pages,Path(__file__).resolve().parents[1],stop),text='2 & 3 minute outlook')
    def close():
        stop.set();root.destroy()
    root.protocol('WM_DELETE_WINDOW',close);root.mainloop()

if __name__=='__main__':
    main()
