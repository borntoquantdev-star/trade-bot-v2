//! Candle history: fetching it from the board's own server, and drawing it.
//!
//! The bot downloads candles to `data/candles/...` and the server hands over
//! the tail of that file. Nothing here invents a bar: if the store has a gap,
//! the chart has a gap, because a drawn candle that nobody traded is a lie
//! that looks like data.
//!
//! The exchange's numbers arrive as text and are parsed to `f64` here, at the
//! last possible moment, because from here on they are only pixel positions.

use std::sync::mpsc::{channel, Receiver, Sender};

use egui::{Align2, Color32, FontId, Rect, Stroke, Ui};

use crate::theme;

#[derive(Debug, Clone)]
pub struct Candle {
    /// open_time, exactly as the store wrote it
    pub at: String,
    pub open: f64,
    pub high: f64,
    pub low: f64,
    pub close: f64,
    /// True for a bar the market has not finished yet: the live price has
    /// been folded into it, so it will keep moving.
    pub forming: bool,
}

impl Candle {
    pub fn rising(&self) -> bool {
        self.close >= self.open
    }
}

/// Where the bars on screen came from. Shown on the card, because a student
/// must never have to guess whether they are looking at the history their own
/// bot downloaded or at the exchange's public feed.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum Source {
    /// The candle store the bot downloaded into.
    Store,
    /// GRVT's public kline REST. No credentials, and nothing the bot has
    /// seen - it is the market, not the bot's view of it.
    Live,
}

impl Source {
    pub fn label(self) -> &'static str {
        match self {
            Source::Store => "คลังบอท",
            Source::Live => "ตลาดสด",
        }
    }
}

#[derive(Debug, Clone, PartialEq)]
pub enum Load {
    Idle,
    Loading,
    Ready,
    /// Not an error on screen unless it really is one: "the bot has not
    /// downloaded candles yet" is a sentence, not a failure.
    Missing(String),
    Failed(String),
}

/// How often the bars are fetched again.
///
/// Without this the chart is drawn once and then only the newest bar ever
/// moves, because the live price is folded into it: ten minutes later the
/// board is still showing the bar that closed ten minutes ago, stretched.
/// That is the whole of "why is the chart behind the exchange's own".
const REFRESH: f64 = 10.0;

/// How far behind the newest stored bar may fall, in bar widths, before the
/// board stops treating the store as a view of the market and asks the
/// exchange instead.
///
/// A bar or two behind is ordinary: the store gains a bar only when the bot
/// downloads again. Ten widths is not ordinary - it is a store nobody is
/// filling, which on 3 December 2026 was a `1m` file pinned at 15 November
/// for the image's `--check` while the market traded eleven thousand dollars
/// lower.
const STALE_WIDTHS: f64 = 10.0;

pub struct History {
    pub rows: Vec<Candle>,
    pub status: Load,
    pub total: usize,
    pub symbol: String,
    pub interval: String,
    pub source: Option<Source>,
    tx: Sender<Result<Fetched, String>>,
    rx: Receiver<Result<Fetched, String>>,
    /// When the request on its way was sent, if there is one. `None` means
    /// nothing is in the air.
    sent_at: Option<f64>,
    /// The frame clock, kept current by `tick`, so the fetches that happen
    /// outside it (the fall-back to the public feed) can be timed too.
    clock: f64,
    limit: usize,
    /// The bar for the period the market is in right now, built from the
    /// live price while neither the store nor the feed has that bar yet.
    /// Kept between frames so its high and low are the ones this period
    /// really traded, not the last price repeated.
    forming: Option<Candle>,
    /// Set once the store has been tried and came back empty, so the public
    /// feed is asked exactly once per instrument rather than every frame.
    fell_back: bool,
    /// When the bars are due to be fetched again, in app seconds.
    due: f64,
}

struct Fetched {
    rows: Vec<Candle>,
    total: usize,
    missing: Option<String>,
    source: Source,
}

impl Default for History {
    fn default() -> Self {
        let (tx, rx) = channel();
        Self {
            rows: Vec::new(),
            status: Load::Idle,
            total: 0,
            symbol: "BTC_USDT_Perp".into(),
            interval: "5m".into(),
            source: None,
            tx,
            rx,
            sent_at: None,
            clock: 0.0,
            limit: 400,
            forming: None,
            fell_back: false,
            due: 0.0,
        }
    }
}

impl History {
    /// Ask the server for the newest `limit` candles. Does nothing while a
    /// request is already out, so a repaint at 60fps cannot flood it.
    pub fn request(&mut self, symbol: &str, interval: &str, limit: usize) {
        if crate::api::still_waiting(self.sent_at, self.clock) {
            return;
        }
        if symbol != self.symbol || interval != self.interval {
            // The bars on screen belong to the old contract or the old
            // timeframe. Keeping them while the new ones travel would fold
            // this market's live price into another market's candles.
            self.rows.clear();
            self.source = None;
        }
        self.symbol = symbol.to_owned();
        self.interval = interval.to_owned();
        self.limit = limit;
        self.fell_back = false;
        self.fetch(Source::Store);
    }

    /// Ask the exchange's public feed instead of the store.
    pub fn request_live(&mut self, symbol: &str, interval: &str, limit: usize) {
        if crate::api::still_waiting(self.sent_at, self.clock) {
            return;
        }
        self.symbol = symbol.to_owned();
        self.interval = interval.to_owned();
        self.limit = limit;
        self.fell_back = true;
        self.fetch(Source::Live);
    }

    /// What a refresh at `now` should do, if anything.
    ///
    /// Pure, so the cadence can be tested without a socket: `Some(source)`
    /// means fetch from there, `None` means there is nothing due.
    pub fn due_now(&self, now: f64, symbol: &str, interval: &str) -> Option<Source> {
        // A request that has been out for longer than the board is willing
        // to wait is written off, so a dropped connection costs one refresh
        // rather than every refresh from here on.
        if crate::api::still_waiting(self.sent_at, now) {
            return None;
        }
        if symbol != self.symbol || interval != self.interval {
            // A new contract or timeframe is not a refresh; it is a new
            // question, and it is asked at once.
            return Some(Source::Store);
        }
        if now < self.due {
            return None;
        }
        // Keep asking whichever source actually had the bars, rather than
        // walking through an empty store every ten seconds to get there.
        Some(if self.fell_back {
            Source::Live
        } else {
            Source::Store
        })
    }

    /// Ask again when it is time. Call once per frame with egui's frame
    /// time, the same clock the feed runs on.
    pub fn tick(&mut self, now: f64, symbol: &str, interval: &str, limit: usize) {
        self.clock = now;
        let Some(source) = self.due_now(now, symbol, interval) else {
            return;
        };
        self.due = now + REFRESH;
        if symbol != self.symbol || interval != self.interval {
            self.request(symbol, interval, limit);
            return;
        }
        self.limit = limit;
        self.fetch(source);
    }

    fn fetch(&mut self, source: Source) {
        self.sent_at = Some(self.clock);
        self.status = Load::Loading;
        let symbol = &self.symbol;
        let interval = &self.interval;
        let limit = self.limit;
        let url = match source {
            Source::Store => {
                format!("/api/candles?symbol={symbol}&interval={interval}&limit={limit}")
            }
            Source::Live => format!("/api/kline?symbol={symbol}&interval={interval}&limit={limit}"),
        };
        let tx = self.tx.clone();
        ehttp::fetch(crate::api::get(crate::api::url(&url)), move |result| {
            let _ = tx.send(decode_response(result, source));
        });
    }

    /// Take whatever the server sent back. Call once per frame.
    ///
    /// An empty store is not the end of the road: the public feed is asked
    /// next, so a student with no API key still gets a real chart. Neither is
    /// a store that stopped being filled - `now` (unix seconds) is what tells
    /// the two apart from a store that is simply a bar behind.
    pub fn poll(&mut self, now: Option<f64>) -> bool {
        let mut changed = false;
        let mut fall_back = false;
        while let Ok(result) = self.rx.try_recv() {
            self.sent_at = None;
            changed = true;
            match result {
                Ok(fetched) => {
                    if let Some(reason) = fetched.missing {
                        self.rows.clear();
                        if fetched.source == Source::Store && !self.fell_back {
                            fall_back = true;
                        } else {
                            self.source = None;
                            self.status = Load::Missing(reason);
                        }
                    } else {
                        self.total = fetched.total;
                        self.rows = fetched.rows;
                        self.source = Some(fetched.source);
                        self.status = Load::Ready;
                        if fetched.source == Source::Store && !self.fell_back && self.stale(now) {
                            fall_back = true;
                        }
                    }
                }
                Err(err) => {
                    self.source = None;
                    self.status = Load::Failed(err);
                }
            }
        }
        if fall_back {
            self.fell_back = true;
            self.fetch(Source::Live);
        }
        changed
    }

    /// How long ago the newest bar on screen should have closed, in seconds.
    ///
    /// `None` when it cannot be told: fewer than two bars, an unparsable
    /// time, or no clock. Negative while the newest bar is still forming.
    pub fn behind(&self, now: Option<f64>) -> Option<f64> {
        let now = now?;
        let opens: Vec<f64> = self
            .rows
            .iter()
            .map(|row| crate::time::unix_of(&row.at))
            .collect::<Option<Vec<f64>>>()?;
        if opens.len() < 2 {
            return None;
        }
        let width = opens[opens.len() - 1] - opens[opens.len() - 2];
        Some(now - (opens[opens.len() - 1] + width))
    }

    /// Is the store so far behind that it is no longer the market?
    pub fn stale(&self, now: Option<f64>) -> bool {
        let Some(behind) = self.behind(now) else {
            return false;
        };
        let Some(width) = self.width() else {
            return false;
        };
        behind > width * STALE_WIDTHS
    }

    /// One bar's length in seconds, by the bars' own spacing.
    fn width(&self) -> Option<f64> {
        let n = self.rows.len();
        if n < 2 {
            return None;
        }
        let last = crate::time::unix_of(&self.rows[n - 1].at)?;
        let before = crate::time::unix_of(&self.rows[n - 2].at)?;
        Some(last - before)
    }

    /// Keep a bar for the period the market is in now.
    ///
    /// The store gains a bar only when the bot downloads again, and a kline
    /// feed hands over bars that have closed, so between one bar and the
    /// next there is a period with no bar at all. Leaving it empty is honest
    /// but useless: the right-hand edge stops at the last closed minute
    /// while the market trades on, which is what a chart is for.
    ///
    /// So that period gets a bar of its own, built from the live price and
    /// marked `forming`, kept between frames so its high and low are the
    /// ones this period really traded. **One period only.** A store nobody
    /// fills does not sprout bars: no live price can say what happened in
    /// the eighteen days that were never recorded.
    fn note_live(&mut self, live: Option<f64>, now: Option<f64>) {
        let (Some(now), Some(width)) = (now, self.width()) else {
            return;
        };
        let last_open = self
            .rows
            .last()
            .and_then(|row| crate::time::unix_of(&row.at));
        let (Some(last_open), true) = (last_open, width > 0.0) else {
            self.forming = None;
            return;
        };
        let open = last_open + width;
        if now < open || now >= open + width {
            // Either the newest stored bar is still trading - folding into
            // it is what that calls for - or the store is more than one bar
            // behind, which no live price can fill in.
            self.forming = None;
            return;
        }
        let Some(price) = live.filter(|price| price.is_finite()) else {
            // The feed went quiet. What was drawn stays drawn; inventing a
            // price for the rest of the period would be worse.
            return;
        };
        let at = crate::time::clock_iso(open);
        match &mut self.forming {
            Some(bar) if bar.at == at => {
                bar.close = price;
                bar.high = bar.high.max(price);
                bar.low = bar.low.min(price);
            }
            _ => {
                self.forming = Some(Candle {
                    at,
                    open: price,
                    high: price,
                    low: price,
                    close: price,
                    forming: true,
                })
            }
        }
    }

    /// The bars to draw: the store's, plus the one the market is in now.
    ///
    /// The live price goes into the newest stored bar while that bar is
    /// still trading, and into a bar of its own once it has closed - see
    /// [`History::note_live`].
    ///
    /// **Never into a bar that has closed.** That is not a late update, it
    /// is one candle drawn across everything that happened in between: on
    /// 3 December 2026 a store pinned at 15 November turned a 64,690 bar
    /// into a single stroke down to 53,426, a move nobody traded in that
    /// minute.
    pub fn with_live(&mut self, live: Option<f64>, now: Option<f64>) -> Vec<Candle> {
        self.note_live(live, now);
        let mut rows = self.rows.clone();
        if let (Some(price), Some(now), Some(newest)) = (live, now, rows.len().checked_sub(1)) {
            if price.is_finite() && bar_of(&rows, now) == Some(newest) {
                let last = &mut rows[newest];
                last.close = price;
                last.high = last.high.max(price);
                last.low = last.low.min(price);
                last.forming = true;
            }
        }
        if let Some(bar) = &self.forming {
            let newest = rows.last().and_then(|row| crate::time::unix_of(&row.at));
            // Gone the moment the real bar for that period arrives: two bars
            // for one period is the same lie from the other end.
            if newest < crate::time::unix_of(&bar.at) {
                rows.push(bar.clone());
            }
        }
        rows
    }
}

fn decode_response(
    result: Result<ehttp::Response, String>,
    source: Source,
) -> Result<Fetched, String> {
    let response = result.map_err(|err| format!("ขอข้อมูลไม่สำเร็จ: {err}"))?;
    if !response.ok {
        return Err(format!("เซิร์ฟเวอร์ตอบ {}", response.status));
    }
    let text = response
        .text()
        .ok_or_else(|| "คำตอบไม่ใช่ข้อความ".to_string())?;
    let value: serde_json::Value =
        serde_json::from_str(text).map_err(|err| format!("อ่าน JSON ไม่ได้: {err}"))?;

    if value.get("present").and_then(|p| p.as_bool()) != Some(true) {
        let reason = value
            .get("reason")
            .and_then(|r| r.as_str())
            .unwrap_or("ไม่มีแท่งเทียน")
            .to_owned();
        return Ok(Fetched {
            rows: Vec::new(),
            total: 0,
            missing: Some(reason),
            source,
        });
    }

    let total = value.get("total").and_then(|t| t.as_u64()).unwrap_or(0) as usize;
    let mut rows = Vec::new();
    if let Some(items) = value.get("rows").and_then(|r| r.as_array()) {
        for item in items {
            // A row that will not parse is dropped, not defaulted to zero:
            // a candle at price 0 would rescale the whole chart.
            let (Some(at), Some(open), Some(high), Some(low), Some(close)) = (
                item.get("t").and_then(|v| v.as_str()),
                num(item.get("o")),
                num(item.get("h")),
                num(item.get("l")),
                num(item.get("c")),
            ) else {
                continue;
            };
            rows.push(Candle {
                at: at.to_owned(),
                open,
                high,
                low,
                close,
                forming: false,
            });
        }
    }
    Ok(Fetched {
        rows,
        total,
        missing: None,
        source,
    })
}

fn num(value: Option<&serde_json::Value>) -> Option<f64> {
    let text = value?.as_str()?;
    let parsed: f64 = text.trim().parse().ok()?;
    parsed.is_finite().then_some(parsed)
}

/// A price the account is committed to, drawn across the candles: an order
/// waiting in the book, the price a position was opened at, its stop.
#[derive(Debug, Clone, PartialEq)]
pub struct Level {
    pub price: f64,
    pub colour: Color32,
    /// Dashed for a price that has not traded yet (an order still waiting,
    /// a stop), solid for one that has (the entry).
    pub dashed: bool,
    pub label: String,
}

/// A moment the account traded, pinned to the bar it happened in.
#[derive(Debug, Clone, PartialEq)]
pub struct Mark {
    /// Unix seconds.
    pub unix: f64,
    pub price: f64,
    pub is_buy: bool,
}

/// Everything drawn over the candles that is not a candle.
#[derive(Debug, Clone, Default, PartialEq)]
pub struct Overlay {
    pub levels: Vec<Level>,
    pub marks: Vec<Mark>,
}

/// Which bar a moment falls in, by the bars' own open times.
///
/// `None` before the first bar, and after the last bar has closed: a trade
/// from outside the bars on screen belongs to no candle, and pinning it to
/// the nearest one would draw it at a time it did not happen.
pub fn bar_of(rows: &[Candle], unix: f64) -> Option<usize> {
    let opens: Vec<f64> = rows
        .iter()
        .map(|row| crate::time::unix_of(&row.at))
        .collect::<Option<Vec<f64>>>()?;
    if opens.len() < 2 || unix < opens[0] {
        return None;
    }
    let width = opens[opens.len() - 1] - opens[opens.len() - 2];
    let index = opens.iter().rposition(|open| *open <= unix)?;
    if index == opens.len() - 1 && unix >= opens[index] + width {
        return None;
    }
    Some(index)
}

/// How much of the card's width the price axis takes.
const AXIS: f32 = 62.0;

/// Draw the candles. Returns false when there was nothing to draw.
pub fn draw(ui: &Ui, area: Rect, rows: &[Candle], live: Option<f64>, over: &Overlay) -> bool {
    if rows.len() < 2 || area.width() < AXIS + 40.0 || area.height() < 40.0 {
        return false;
    }
    let plot = Rect::from_min_max(area.min, egui::pos2(area.max.x - AXIS, area.max.y));

    let mut lo = f64::INFINITY;
    let mut hi = f64::NEG_INFINITY;
    for row in rows {
        lo = lo.min(row.low);
        hi = hi.max(row.high);
    }
    // Every line the account is committed to stays on the chart: a stop
    // drawn off the top edge is a stop nobody knows is there.
    for price in live.into_iter().chain(over.levels.iter().map(|l| l.price)) {
        lo = lo.min(price);
        hi = hi.max(price);
    }
    if !lo.is_finite() || !hi.is_finite() {
        return false;
    }
    // A flat market would divide by zero and draw a chart with no height.
    let pad = ((hi - lo) * 0.08).max(hi.abs() * 1e-6).max(f64::EPSILON);
    let (lo, hi) = (lo - pad, hi + pad);
    let span = hi - lo;

    let y_of = |price: f64| plot.max.y - ((price - lo) / span) as f32 * plot.height();
    let step = plot.width() / rows.len() as f32;
    let body = (step * 0.62).clamp(1.0, 14.0);

    let painter = ui.painter();

    // Horizontal guides, drawn first so candles sit on top.
    for i in 0..=3 {
        let price = lo + span * (i as f64 / 3.0);
        let y = y_of(price);
        painter.hline(plot.x_range(), y, Stroke::new(1.0, theme::GRID));
        // Keep the label inside the card: the top and bottom guides sit on
        // the edge, and half a line of text would be clipped away there.
        painter.text(
            egui::pos2(
                area.max.x - 4.0,
                y.clamp(area.min.y + 6.0, area.max.y - 6.0),
            ),
            Align2::RIGHT_CENTER,
            fmt_price(price, span),
            FontId::monospace(9.5),
            theme::FAINT,
        );
    }

    for (i, row) in rows.iter().enumerate() {
        let x = plot.min.x + step * (i as f32 + 0.5);
        // Green and red, never the accent: orange on this board means
        // "system", and a candle is money.
        let colour = if row.rising() { theme::OK } else { theme::BAD };
        let colour = if row.forming {
            colour.gamma_multiply(0.75)
        } else {
            colour
        };

        painter.vline(
            x,
            egui::Rangef::new(y_of(row.high), y_of(row.low)),
            Stroke::new(1.0, colour),
        );

        let top = y_of(row.open.max(row.close));
        let bottom = y_of(row.open.min(row.close));
        let rect = Rect::from_min_max(
            egui::pos2(x - body / 2.0, top),
            // A doji would be a zero-height rectangle, which paints nothing.
            egui::pos2(x + body / 2.0, bottom.max(top + 1.0)),
        );
        painter.rect_filled(rect, 1, colour);
    }

    // The account's own prices, over the candles and under the live price.
    for level in &over.levels {
        let y = y_of(level.price);
        if level.dashed {
            dashed_hline(ui, plot.x_range(), y, level.colour);
        } else {
            painter.hline(plot.x_range(), y, Stroke::new(1.5, level.colour));
        }
        tag(
            ui,
            egui::pos2(plot.max.x + 2.0, y),
            &fmt_price(level.price, span),
            theme::CANVAS,
            level.colour,
        );
        // The words sit on the left, where no price tag is.
        let galley = painter.layout_no_wrap(
            level.label.clone(),
            FontId::proportional(10.5),
            theme::CANVAS,
        );
        let at = egui::pos2(
            plot.min.x + 4.0,
            (y - galley.size().y - 2.0).max(plot.min.y),
        );
        let back = Rect::from_min_size(at, galley.size()).expand2(egui::vec2(3.0, 1.0));
        painter.rect_filled(back, 2, level.colour);
        painter.galley(at, galley, theme::CANVAS);
    }

    // Where it traded: an upward triangle under a buy, a downward one over a
    // sell, its point on the price it traded at.
    for mark in &over.marks {
        let Some(index) = bar_of(rows, mark.unix) else {
            continue;
        };
        let x = plot.min.x + step * (index as f32 + 0.5);
        let y = y_of(mark.price);
        let size = 6.0;
        let (points, colour) = if mark.is_buy {
            (
                vec![
                    egui::pos2(x, y),
                    egui::pos2(x + size, y + size * 1.6),
                    egui::pos2(x - size, y + size * 1.6),
                ],
                theme::OK,
            )
        } else {
            (
                vec![
                    egui::pos2(x, y),
                    egui::pos2(x - size, y - size * 1.6),
                    egui::pos2(x + size, y - size * 1.6),
                ],
                theme::BAD,
            )
        };
        painter.add(egui::Shape::convex_polygon(
            points,
            colour,
            Stroke::new(1.0, theme::CANVAS),
        ));
    }

    // The live price: a dashed rule and a tag on the axis. Cream, because a
    // price is not a profit and must not borrow the colour of one.
    if let Some(price) = live {
        let y = y_of(price);
        dashed_hline(ui, plot.x_range(), y, theme::MUTED);
        tag(
            ui,
            egui::pos2(plot.max.x + 2.0, y),
            &fmt_price(price, span),
            theme::CANVAS,
            theme::MUTED,
        );
    }

    // The last close, tagged in its own direction's colour.
    if let Some(last) = rows.last() {
        let y = y_of(last.close);
        let colour = if last.rising() { theme::OK } else { theme::BAD };
        tag(
            ui,
            egui::pos2(plot.max.x + 2.0, y),
            &fmt_price(last.close, span),
            theme::CANVAS,
            colour,
        );
    }
    true
}

fn dashed_hline(ui: &Ui, x: egui::Rangef, y: f32, colour: Color32) {
    let painter = ui.painter();
    let mut x0 = x.min;
    while x0 < x.max {
        let x1 = (x0 + 4.0).min(x.max);
        painter.hline(egui::Rangef::new(x0, x1), y, Stroke::new(1.0, colour));
        x0 += 8.0;
    }
}

fn tag(ui: &Ui, at: egui::Pos2, text: &str, ink: Color32, fill: Color32) {
    let painter = ui.painter();
    let galley = painter.layout_no_wrap(text.to_owned(), FontId::monospace(9.5), ink);
    let rect = Rect::from_min_size(
        egui::pos2(at.x, at.y - galley.size().y / 2.0 - 2.0),
        galley.size() + egui::vec2(8.0, 4.0),
    );
    painter.rect_filled(rect, 3, fill);
    painter.galley(rect.min + egui::vec2(4.0, 2.0), galley, ink);
}

/// Enough decimals to tell two gridlines apart, and no more.
fn fmt_price(price: f64, span: f64) -> String {
    let decimals = if span >= 100.0 {
        1
    } else if span >= 1.0 {
        2
    } else {
        4
    };
    format!("{price:.decimals$}")
}

#[cfg(test)]
mod tests {
    use super::*;

    fn row(open: f64, close: f64) -> Candle {
        Candle {
            at: "2026-01-01T00:00:00+00:00".into(),
            open,
            high: open.max(close) + 1.0,
            low: open.min(close) - 1.0,
            close,
            forming: false,
        }
    }

    /// Two bars a minute apart, so the newest one has a window to be in.
    fn minute_rows() -> Vec<Candle> {
        vec![
            Candle {
                at: "2026-01-01T00:00:00+00:00".into(),
                ..row(10.0, 11.0)
            },
            Candle {
                at: "2026-01-01T00:01:00+00:00".into(),
                ..row(11.0, 12.0)
            },
        ]
    }

    /// 2026-01-01T00:01:30Z - half way through the newest bar.
    const MID_BAR: f64 = 1_767_225_690.0;

    #[test]
    fn the_bars_are_asked_for_again_so_the_chart_does_not_fall_behind() {
        let mut history = History::default();
        history.status = Load::Ready;
        // Nothing is due straight after a fetch...
        history.due = 100.0;
        assert_eq!(history.due_now(50.0, "BTC_USDT_Perp", "5m"), None);
        // ...and then it is.
        assert_eq!(
            history.due_now(100.0, "BTC_USDT_Perp", "5m"),
            Some(Source::Store)
        );
    }

    #[test]
    fn a_refresh_goes_back_to_whichever_source_had_the_bars() {
        let mut history = History::default();
        history.due = 0.0;
        history.fell_back = true;
        assert_eq!(
            history.due_now(1.0, "BTC_USDT_Perp", "5m"),
            Some(Source::Live),
            "คลังบอทว่างไปแล้ว ไม่ต้องเดินผ่านมันทุกสิบวินาที"
        );
    }

    #[test]
    fn a_new_timeframe_is_asked_at_once_rather_than_at_the_next_refresh() {
        let mut history = History::default();
        history.due = 1_000.0;
        assert_eq!(
            history.due_now(0.0, "BTC_USDT_Perp", "1h"),
            Some(Source::Store)
        );
        assert_eq!(
            history.due_now(0.0, "ETH_USDT_Perp", "5m"),
            Some(Source::Store)
        );
    }

    #[test]
    fn nothing_is_asked_while_an_answer_is_still_on_its_way() {
        let mut history = History::default();
        history.sent_at = Some(95.0);
        history.due = 0.0;
        assert_eq!(history.due_now(100.0, "BTC_USDT_Perp", "1h"), None);
    }

    #[test]
    fn an_answer_that_never_came_does_not_freeze_the_chart_for_ever() {
        let mut history = History::default();
        history.sent_at = Some(0.0);
        history.due = 0.0;
        assert_eq!(
            history.due_now(crate::api::LOST + 1.0, "BTC_USDT_Perp", "5m"),
            Some(Source::Store),
            "เลยเวลารอแล้ว ต้องถามใหม่"
        );
    }

    #[test]
    fn changing_timeframe_throws_away_the_old_timeframes_bars() {
        let mut history = History::default();
        history.rows = vec![row(10.0, 11.0)];
        history.source = Some(Source::Live);
        history.request("BTC_USDT_Perp", "1h", 400);
        assert!(history.rows.is_empty(), "แท่งของ 5m ต้องไม่ค้างอยู่บนกราฟ 1h");
        assert_eq!(history.source, None);
        assert_eq!(history.interval, "1h");
    }

    #[test]
    fn a_trade_lands_on_the_bar_it_happened_in() {
        let bars: Vec<Candle> = ["2026-11-16T04:00:00+00:00", "2026-11-16T04:05:00+00:00"]
            .iter()
            .map(|at| Candle {
                at: at.to_string(),
                ..row(1.0, 2.0)
            })
            .collect();
        let start = crate::time::unix_of("2026-11-16T04:00:00+00:00").unwrap();
        assert_eq!(bar_of(&bars, start - 1.0), None, "ก่อนแท่งแรกไม่อยู่ในแท่งไหน");
        assert_eq!(bar_of(&bars, start), Some(0));
        assert_eq!(bar_of(&bars, start + 299.0), Some(0));
        assert_eq!(bar_of(&bars, start + 300.0), Some(1));
        assert_eq!(bar_of(&bars, start + 599.0), Some(1), "แท่งล่าสุดยังไม่ปิด");
        assert_eq!(bar_of(&bars, start + 600.0), None, "หลังแท่งล่าสุดปิดไม่ใช่แท่งนี้");
    }

    #[test]
    fn a_candle_knows_which_way_it_went() {
        assert!(row(10.0, 11.0).rising());
        assert!(!row(11.0, 10.0).rising());
        assert!(row(10.0, 10.0).rising(), "แท่งเท่าทุนนับเป็นขึ้น ไม่ใช่ลง");
    }

    #[test]
    fn the_live_price_is_folded_into_the_newest_bar_only() {
        let mut history = History::default();
        history.rows = minute_rows();
        let drawn = history.with_live(Some(15.0), Some(MID_BAR));
        assert_eq!(drawn.len(), 2);
        assert_eq!(drawn[0].close, 11.0, "แท่งเก่าต้องไม่ถูกแตะ");
        assert_eq!(drawn[1].close, 15.0);
        assert_eq!(drawn[1].high, 15.0, "ราคาสดที่สูงกว่าต้องดันยอดแท่งขึ้น");
        assert!(drawn[1].forming);
    }

    #[test]
    fn without_a_live_price_the_bars_are_left_exactly_as_stored() {
        let mut history = History::default();
        history.rows = vec![row(10.0, 11.0)];
        let drawn = history.with_live(None, Some(MID_BAR));
        assert_eq!(drawn[0].close, 11.0);
        assert!(!drawn[0].forming);
    }

    #[test]
    fn a_response_that_says_the_store_is_empty_is_not_a_failure() {
        let body = r#"{"present":false,"reason":"ยังไม่มีไฟล์"}"#;
        let fetched = decode_response(
            Ok(ehttp::Response {
                url: "/api/candles".into(),
                ok: true,
                status: 200,
                status_text: "OK".into(),
                headers: Default::default(),
                bytes: body.as_bytes().to_vec(),
            }),
            Source::Store,
        )
        .expect("ไม่ควรเป็น Err");
        assert!(fetched.missing.is_some());
        assert!(fetched.rows.is_empty());
    }

    #[test]
    fn rows_arrive_as_text_and_become_numbers_here() {
        let body = r#"{"present":true,"total":2,"rows":[
            {"t":"a","o":"10","h":"12","l":"9","c":"11","v":"0"},
            {"t":"b","o":"11","h":"13","l":"10","c":"12.5","v":"0"}]}"#;
        let fetched = decode_response(
            Ok(ehttp::Response {
                url: "/api/candles".into(),
                ok: true,
                status: 200,
                status_text: "OK".into(),
                headers: Default::default(),
                bytes: body.as_bytes().to_vec(),
            }),
            Source::Store,
        )
        .expect("ควรอ่านได้");
        assert_eq!(fetched.total, 2);
        assert_eq!(fetched.rows.len(), 2);
        assert_eq!(fetched.rows[1].close, 12.5);
    }

    #[test]
    fn a_row_that_will_not_parse_is_dropped_not_turned_into_zero() {
        let body = r#"{"present":true,"total":2,"rows":[
            {"t":"a","o":"10","h":"12","l":"9","c":"11","v":"0"},
            {"t":"b","o":"","h":"13","l":"10","c":"x","v":"0"}]}"#;
        let fetched = decode_response(
            Ok(ehttp::Response {
                url: "/api/candles".into(),
                ok: true,
                status: 200,
                status_text: "OK".into(),
                headers: Default::default(),
                bytes: body.as_bytes().to_vec(),
            }),
            Source::Store,
        )
        .expect("ควรอ่านได้");
        assert_eq!(fetched.rows.len(), 1, "แท่งที่พังต้องหายไป ไม่ใช่กลายเป็นราคา 0");
    }

    #[test]
    fn when_neither_source_has_bars_the_card_is_told_why() {
        // The store came back empty and the public feed was already tried,
        // so there is nothing left to fall back to and the reason must reach
        // the screen rather than leaving a blank card.
        let mut history = History::default();
        history.fell_back = true;
        history
            .tx
            .send(Ok(Fetched {
                rows: Vec::new(),
                total: 0,
                missing: Some("ยังไม่มีไฟล์".into()),
                source: Source::Live,
            }))
            .unwrap();
        assert!(history.poll(None));
        assert_eq!(history.status, Load::Missing("ยังไม่มีไฟล์".into()));
        assert_eq!(history.source, None);
    }

    #[test]
    fn bars_from_the_public_feed_are_labelled_as_the_market_not_the_bot() {
        let mut history = History::default();
        history
            .tx
            .send(Ok(Fetched {
                rows: vec![row(10.0, 11.0), row(11.0, 12.0)],
                total: 2,
                missing: None,
                source: Source::Live,
            }))
            .unwrap();
        assert!(history.poll(None));
        assert_eq!(history.source, Some(Source::Live));
        assert_eq!(Source::Live.label(), "ตลาดสด");
        assert_eq!(Source::Store.label(), "คลังบอท");
    }

    #[test]
    fn a_price_is_printed_with_enough_decimals_to_tell_gridlines_apart() {
        assert_eq!(fmt_price(73_280.123, 500.0), "73280.1");
        assert_eq!(fmt_price(12.3456, 4.0), "12.35");
        assert_eq!(fmt_price(0.123456, 0.01), "0.1235");
    }
}

#[cfg(test)]
mod stale_store_tests {
    use super::*;

    /// 15 November, the file the image's `--check` is pinned to.
    const OLD: &str = "2026-11-16T08:10:00+00:00";
    const OLDER: &str = "2026-11-16T08:09:00+00:00";

    fn pinned() -> History {
        let mut history = History::default();
        history.rows = vec![
            Candle {
                at: OLDER.into(),
                open: 64_690.0,
                high: 64_695.0,
                low: 64_689.0,
                close: 64_690.0,
                forming: false,
            },
            Candle {
                at: OLD.into(),
                open: 64_690.0,
                high: 64_695.0,
                low: 64_689.0,
                close: 64_690.0,
                forming: false,
            },
        ];
        history
    }

    /// 3 December, 10:00 UTC, with BTC at 53,426.
    const TODAY: f64 = 1_796_292_000.0;

    #[test]
    fn todays_price_is_not_folded_into_a_bar_that_closed_in_november() {
        let drawn = pinned().with_live(Some(53_426.0), Some(TODAY));

        let last = drawn.last().expect("the bars are still drawn");
        assert_eq!(
            last.low, 64_689.0,
            "one candle must not span eleven thousand dollars"
        );
        assert_eq!(
            last.close, 64_690.0,
            "the bar closed in November and is finished"
        );
        assert!(!last.forming, "nothing is forming it");
    }

    #[test]
    fn a_bar_the_market_is_still_trading_does_take_the_live_price() {
        let mut history = pinned();
        let at = crate::time::unix_of(OLD).expect("parses");
        let drawn = history.with_live(Some(64_800.0), Some(at + 30.0));
        assert_eq!(drawn.last().unwrap().close, 64_800.0);
        assert!(drawn.last().unwrap().forming);

        // And the same bar, once its minute is over, does not: the price
        // goes into a bar of its own instead.
        history.rows = drawn;
        let after = history.with_live(Some(70_000.0), Some(at + 61.0));
        assert_eq!(after.len(), 3, "the next minute got its own bar");
        assert_eq!(
            after[1].high, 64_800.0,
            "the minute is over and the bar is finished"
        );
        assert_eq!(after[2].close, 70_000.0);
    }

    #[test]
    fn a_store_nobody_fills_is_called_stale_and_a_late_one_is_not() {
        let history = pinned();
        let at = crate::time::unix_of(OLD).expect("parses");

        assert!(
            !history.stale(Some(at + 120.0)),
            "two minutes behind is ordinary"
        );
        assert!(history.stale(Some(TODAY)), "a fortnight behind is not");
        assert!(!history.stale(None), "without a clock, no accusation");
    }

    #[test]
    fn how_far_behind_is_measured_from_when_the_bar_should_have_closed() {
        let history = pinned();
        let at = crate::time::unix_of(OLD).expect("parses");

        assert_eq!(history.behind(Some(at + 60.0)), Some(0.0), "just closed");
        assert_eq!(history.behind(Some(at + 90.0)), Some(30.0));
        assert_eq!(history.behind(None), None);
    }
}

#[cfg(test)]
mod forming_bar_tests {
    use super::*;

    const OPEN_A: &str = "2026-12-03T10:38:00+00:00";
    const OPEN_B: &str = "2026-12-03T10:39:00+00:00";
    /// 10:39:00Z, when the second bar opens.
    const B: f64 = 1_796_294_340.0;

    fn two_minutes() -> History {
        let mut history = History::default();
        history.rows = vec![bar(OPEN_A, 53_400.0), bar(OPEN_B, 53_420.0)];
        history
    }

    fn bar(at: &str, close: f64) -> Candle {
        Candle {
            at: at.into(),
            open: close,
            high: close,
            low: close,
            close,
            forming: false,
        }
    }

    #[test]
    fn once_the_newest_bar_has_closed_the_next_minute_gets_a_bar_of_its_own() {
        let mut history = two_minutes();

        // 10:40:10 - the 10:39 bar closed ten seconds ago and the store has
        // not caught up. The chart must not stop at 10:39.
        let drawn = history.with_live(Some(53_500.0), Some(B + 70.0));

        assert_eq!(drawn.len(), 3, "a bar for the minute being traded");
        let now = drawn.last().unwrap();
        assert_eq!(
            crate::time::unix_of(&now.at),
            Some(B + 60.0),
            "it opens at 10:40"
        );
        assert_eq!(now.close, 53_500.0);
        assert!(now.forming, "and it says it is still forming");
        assert_eq!(drawn[1].close, 53_420.0, "the closed bar is left alone");
    }

    #[test]
    fn the_bar_being_traded_keeps_the_high_and_low_of_its_own_minute() {
        let mut history = two_minutes();
        history.with_live(Some(53_500.0), Some(B + 70.0));
        history.with_live(Some(53_300.0), Some(B + 80.0));
        let drawn = history.with_live(Some(53_450.0), Some(B + 90.0));

        let now = drawn.last().unwrap();
        assert_eq!(now.high, 53_500.0, "the minute's high, not the last price");
        assert_eq!(now.low, 53_300.0);
        assert_eq!(now.close, 53_450.0);
        assert_eq!(
            now.open, 53_500.0,
            "the first price of the minute opened it"
        );
    }

    #[test]
    fn the_invented_bar_disappears_when_the_real_one_arrives() {
        let mut history = two_minutes();
        history.with_live(Some(53_500.0), Some(B + 70.0));

        // The feed catches up: 10:40 is a real bar now.
        history
            .rows
            .push(bar("2026-12-03T10:40:00+00:00", 53_480.0));
        let drawn = history.with_live(Some(53_490.0), Some(B + 90.0));

        assert_eq!(drawn.len(), 3, "one bar for 10:40, not two");
        assert_eq!(
            drawn.last().unwrap().close,
            53_490.0,
            "and it takes the live price"
        );
    }

    #[test]
    fn a_store_further_behind_than_one_bar_grows_nothing() {
        let mut history = two_minutes();

        // Half an hour later: thirty minutes nobody recorded. A bar here
        // would claim the price never moved in between.
        let drawn = history.with_live(Some(52_000.0), Some(B + 1_800.0));

        assert_eq!(drawn.len(), 2, "the store's own bars and nothing else");
        assert!(!drawn.last().unwrap().forming);
    }

    #[test]
    fn a_quiet_feed_leaves_the_bar_that_was_already_drawn() {
        let mut history = two_minutes();
        history.with_live(Some(53_500.0), Some(B + 70.0));

        let drawn = history.with_live(None, Some(B + 80.0));

        assert_eq!(drawn.len(), 3, "it does not blink out when the feed stalls");
        assert_eq!(
            drawn.last().unwrap().close,
            53_500.0,
            "frozen at the last price seen"
        );
    }
}
