from django.shortcuts import render
from django.http import JsonResponse, HttpResponse
from rest_framework import viewsets, permissions
from .models import Trade, UserTradeSettings
from .serializers import TradeSerializer
from .forms import TradeForm, UserTradeSettingsForm, TradesImportForm, ProfileForm
from django.contrib.auth.decorators import login_required
from django.shortcuts import render, redirect, get_object_or_404
from django.contrib import messages
from django.utils import timezone
from django.core.paginator import Paginator
from django.db.models import F, Case, When, Value, DecimalField, ExpressionWrapper, Q, Sum, Count, IntegerField, Avg
import csv
from django.db.models.functions import TruncDate
import calendar as _cal
from datetime import date, datetime, timedelta
import openpyxl
from io import TextIOWrapper
import re

PNL_EXPR = Case(
    When(side="BUY",  then=(F("exit_price") - F("price")) * F("quantity")),
    When(side="SELL", then=(F("price") - F("exit_price")) * F("quantity")),
    default=None,
    output_field=DecimalField(max_digits=16, decimal_places=2),
)

EXPECTED = ["entry_time","symbol","side","quantity","price","exit_price","exit_time","notes"]


def _dashboard_context(request):
    closed = Trade.objects.filter(owner=request.user, exit_price__isnull=False)
    pnl_value = ExpressionWrapper(PNL_EXPR, output_field=DecimalField(max_digits=16, decimal_places=2))
    closed = closed.annotate(pnl_value=pnl_value)

    agg = closed.aggregate(
        total_pnl=Sum("pnl_value"),
        avg_pnl=Avg("pnl_value"),
        wins=Sum(Case(When(pnl_value__gt=0, then=1), default=0, output_field=IntegerField())),
    )
    trade_count = closed.count()
    wins = agg["wins"] or 0
    win_rate = (wins / trade_count * 100.0) if trade_count else 0.0

    recent_trades = (
        closed.order_by("-exit_time")
              .values("exit_time", "symbol", "side", "quantity", "pnl_value")[:5]
    )
    return {
        "trade_count": trade_count,
        "total_pnl": agg["total_pnl"] or 0,
        "avg_pnl": agg["avg_pnl"] or 0,
        "win_rate": win_rate,
        "recent_trades": recent_trades,
        "now": timezone.now(),
    }

def healthz(_request):
    return JsonResponse({"status": "ok"})

def home(request):
    if not request.user.is_authenticated:
        return render(request, "landing.html", {"now": timezone.now()})
    return render(request, "dashboard.html", _dashboard_context(request))

def _annotate_pnl(qs):
    buy_expr  = (F("exit_price") - F("price")) * F("quantity")
    sell_expr = (F("price") - F("exit_price")) * F("quantity")
    return qs.annotate(
        pnl_value=Case(
            When(exit_price__isnull=True, then=Value(None)),
            When(side="BUY",  then=ExpressionWrapper(buy_expr,  output_field=DecimalField(max_digits=12, decimal_places=2))),
            When(side="SELL", then=ExpressionWrapper(sell_expr, output_field=DecimalField(max_digits=12, decimal_places=2))),
            default=Value(None),
            output_field=DecimalField(max_digits=12, decimal_places=2),
        )
    )

# --- helper: parse datetime from query params (accepts date or datetime-local) ---
def _parse_dt(s):
    if not s:
        return None

    # Try multiple timestamp formats
    formats = [
        "%Y-%m-%dT%H:%M",        # 2025-10-21T09:50
        "%Y-%m-%d %H:%M:%S",     # 2025-10-21 09:50:01
        "%Y-%m-%d",              # 2025-10-21
        "%m/%d/%y %I:%M:%S%p",   # 10/21/25 09:50:01AM  ✅ your format
        "%m/%d/%Y %I:%M:%S%p",   # 10/21/2025 09:50:01AM (4-digit year)
        "%m/%d/%y %I:%M%p",      # 10/21/25 09:50AM (no seconds)
    ]

    for fmt in formats:
        try:
            dt = datetime.strptime(s.strip(), fmt)
            return timezone.make_aware(dt)
        except Exception:
            continue

    # Return None if all formats fail
    return None


def _excel_serial_to_datetime(n: float):
    """Convert Excel serial date/time to a timezone-aware datetime."""
    # Excel's day 0 is 1899-12-30 (with the 1900 leap-year bug baked in).
    origin = datetime(1899, 12, 30)
    dt = origin + timedelta(days=float(n))
    # openpyxl/pure Excel serials are naive; make aware in project TZ
    return timezone.make_aware(dt) if timezone.is_naive(dt) else dt

def _coerce_dt_any(val):
    """
    Parse many date/time string formats into an aware datetime.
    Handles e.g. '10/21/25 09:50:01AM' and variants.
    """
    if not val:
        return None
    if isinstance(val, datetime):
        return timezone.make_aware(val) if timezone.is_naive(val) else val

    s = str(val).strip()
    # Normalize AM/PM spacing (allow "  AM" or "AM")
    s = re.sub(r"\s*(AM|PM)$", r"\1", s, flags=re.IGNORECASE)

    fmts = [
        # Your CSV style (2-digit year, 12h clock)
        "%m/%d/%y %I:%M:%S%p",  # 10/21/25 09:50:01AM
        "%m/%d/%y %I:%M%p",     # 10/21/25 09:50AM (no seconds)
        "%m/%d/%Y %I:%M:%S%p",  # 10/21/2025 09:50:01AM
        "%m/%d/%Y %I:%M%p",     # 10/21/2025 09:50AM

        # ISO-ish
        "%Y-%m-%d %H:%M:%S",    # 2025-10-21 09:50:01
        "%Y-%m-%d %H:%M",       # 2025-10-21 09:50
        "%Y-%m-%dT%H:%M:%S",    # 2025-10-21T09:50:01
        "%Y-%m-%dT%H:%M",       # 2025-10-21T09:50
        "%Y-%m-%d",             # 2025-10-21 (date only)

        # US 24h variants (if any)
        "%m/%d/%Y %H:%M:%S",
        "%m/%d/%Y %H:%M",
        "%m/%d/%y %H:%M:%S",
        "%m/%d/%y %H:%M",
    ]

    for fmt in fmts:
        try:
            dt = datetime.strptime(s, fmt)
            return timezone.make_aware(dt)
        except ValueError:
            pass
    return None


def _month_bounds(year: int, month: int):
    start = date(year, month, 1)
    if month == 12:
        next_month = date(year + 1, 1, 1)
    else:
        next_month = date(year, month + 1, 1)
    return start, next_month  # [start, next_month)

def _coerce_decimal(s):
    if s in (None, ""):
        return None
    # allow commas, spaces
    return float(str(s).replace(",", "").strip())


def _color_for_pnl(pnl: float | None, max_abs: float) -> str:
    """
    Return a hex color for the cell background.
    - Positive => green scale
    - Negative => red scale
    - None/0 => neutral light gray
    Intensity ∝ |pnl| / max_abs with a floor for visibility.
    """
    if not pnl or max_abs <= 0:
        return "#f2f2f2"  # neutral
    ratio = min(abs(pnl) / max_abs, 1.0)
    ratio = max(ratio, 0.15)  # minimum visible tint
    # Simple lerp between light and stronger tone
    if pnl > 0:
        # green-ish
        r, g, b = (220 - int(120 * ratio), 255 - int(60 * ratio), 220 - int(120 * ratio))
    else:
        # red-ish
        r, g, b = (255 - int(60 * ratio), 220 - int(120 * ratio), 220 - int(120 * ratio))
    return f"#{r:02x}{g:02x}{b:02x}"

@login_required
def trades_calendar_page(request):
    """
    Monthly calendar colored by realized PnL.
    Hover shows PnL, #trades, wins, win rate. Click a day to jump to filtered list.
    """
    today = timezone.localdate()
    has_query_month = ("month" in request.GET) or ("year" in request.GET)

    if not has_query_month:
        # 1) most recent closed trade (by exit_time)
        latest_exit = (
            Trade.objects
            .filter(owner=request.user, exit_time__isnull=False)
            .order_by("-exit_time")
            .values_list("exit_time", flat=True)
            .first()
        )
        # 2) else most recent entry_time
        latest_entry = (
            None if latest_exit else
            Trade.objects
            .filter(owner=request.user)
            .order_by("-entry_time")
            .values_list("entry_time", flat=True)
            .first()
        )

        dt = latest_exit or latest_entry
        if dt is not None:
            dt = timezone.localtime(dt)  # ensure local tz
            default_year, default_month = dt.year, dt.month
        else:
            default_year, default_month = today.year, today.month
    else:
        default_year, default_month = today.year, today.month

    try:
        year = int(request.GET.get("year", default_year))
        month = int(request.GET.get("month", default_month))
        if not (1 <= month <= 12):
            raise ValueError
    except (TypeError, ValueError):
        year, month = default_year, default_month

    start, next_month = _month_bounds(year, month)

    # Week layout & headers (0=Mon, 6=Sun)
    first_weekday = 0
    cal = _cal.Calendar(firstweekday=first_weekday)
    weekdays = [_cal.day_abbr[(first_weekday + i) % 7] for i in range(7)]
    weeks = cal.monthdatescalendar(year, month)

    # ----- FIXED: define once, then reuse consistently -----
    pnl_value_expr = ExpressionWrapper(
        PNL_EXPR, output_field=DecimalField(max_digits=16, decimal_places=2)
    )

    # Closed trades in the month (by exit_time) → per-day stats
    qs = (
        Trade.objects
        .filter(
            owner=request.user,
            exit_price__isnull=False,
            exit_time__gte=start,
            exit_time__lt=next_month,
        )
        # Step A: add day + pnl_value
        .annotate(
            day=TruncDate("exit_time"),
            pnl_value=pnl_value_expr,
        )
        # Step B: now we can reference the annotation name 'pnl_value'
        .annotate(
            is_win=Case(
                When(pnl_value__gt=0, then=1),
                default=0,
                output_field=IntegerField(),
            ),
        )
        # Step C: group & aggregate
        .values("day")
        .annotate(
            pnl=Sum("pnl_value"),
            trades=Count("id"),
            wins=Sum("is_win"),
        )
        .order_by("day")
    )


    # Build map of day → stats
    day_stats = {}
    for row in qs:
        d = row["day"]
        pnl = float(row["pnl"] or 0)
        trades = int(row["trades"] or 0)
        wins = int(row["wins"] or 0)
        win_rate = (wins / trades * 100.0) if trades else 0.0
        day_stats[d] = {"pnl": pnl, "trades": trades, "wins": wins, "win_rate": win_rate}

    max_abs = max((abs(v["pnl"]) for v in day_stats.values()), default=0.0)
    month_total_pnl = sum(v["pnl"] for v in day_stats.values())

    # Build cells
    grid = []
    for week in weeks:
        row = []
        for d in week:
            in_month = (d.month == month)
            stats = day_stats.get(d) if in_month else None
            pnl = stats["pnl"] if stats else None
            color = _color_for_pnl(pnl, max_abs) if in_month else "#ffffff"
            link = f"/trades/?start={d.isoformat()}&end={d.isoformat()}" if in_month else None

            if stats:
                tooltip = (
                    f"{d.isoformat()}\n"
                    f"PnL: {stats['pnl']:.2f}\n"
                    f"Trades: {stats['trades']}  "
                    f"Wins: {stats['wins']}  "
                    f"Win rate: {stats['win_rate']:.0f}%"
                )
            elif in_month:
                tooltip = f"{d.isoformat()}\nNo closed trades"
            else:
                tooltip = ""

            row.append({
                "date": d,
                "in_month": in_month,
                "pnl": pnl,
                "color": color,
                "link": link,
                "tooltip": tooltip,
            })
        grid.append(row)

    prev_y, prev_m = (year - 1, 12) if month == 1 else (year, month - 1)
    next_y, next_m = (year + 1, 1) if month == 12 else (year, month + 1)

    context = {
        "year": year,
        "month": month,
        "month_name": _cal.month_name[month],
        "weekdays": weekdays,
        "grid": grid,
        "has_data": max_abs > 0,
        "legend_max": f"{max_abs:.2f}",
        "prev_link": f"?year={prev_y}&month={prev_m}",
        "next_link": f"?year={next_y}&month={next_m}",
        "month_total_pnl": month_total_pnl,
    }
    return render(request, "trades/calendar.html", context)

@login_required
def api_trade_pnl_series(request):
    """
    Returns each CLOSED trade's realized PnL in chronological order (by exit_time).
    Filterable via ?symbol=&side=&start=&end= (same semantics as your other chart APIs).
    """
    qs = Trade.objects.filter(owner=request.user, exit_price__isnull=False)

    # filters
    symbol = (request.GET.get("symbol") or "").strip()
    side   = (request.GET.get("side") or "").strip().upper()
    start  = (request.GET.get("start") or "").strip()
    end    = (request.GET.get("end") or "").strip()

    if symbol:
        qs = qs.filter(symbol__icontains=symbol)
    if side in {"BUY", "SELL"}:
        qs = qs.filter(side=side)

    start_dt = _parse_dt(start)
    end_dt   = _parse_dt(end)
    if start_dt:
        qs = qs.filter(exit_time__gte=start_dt)
    if end_dt:
        if len(end) == 10:
            qs = qs.filter(exit_time__lt=_parse_dt(end) + timezone.timedelta(days=1))
        else:
            qs = qs.filter(exit_time__lte=end_dt)

    # compute per-trade realized PnL (adjust to subtract fees if you track them)
    pnl_expr = ExpressionWrapper(PNL_EXPR, output_field=DecimalField(max_digits=16, decimal_places=2))
    qs = qs.order_by("exit_time").values("id", "exit_time", "symbol").annotate(pnl=pnl_expr)

    labels = [row["exit_time"].isoformat(timespec="seconds") for row in qs]  # x-axis labels
    values = [float(row["pnl"] or 0) for row in qs]

    return JsonResponse({"labels": labels, "values": values})



@login_required
def trades_charts_page(request):
    return render(request, "trades/charts.html")

@login_required
def api_daily_pnl(request):
    qs = Trade.objects.filter(owner=request.user, exit_price__isnull=False)

    # filters: symbol/side/date range (by exit_time)
    symbol = (request.GET.get("symbol") or "").strip()
    side   = (request.GET.get("side") or "").strip().upper()
    start  = (request.GET.get("start") or "").strip()
    end    = (request.GET.get("end") or "").strip()

    if symbol:
        qs = qs.filter(symbol__icontains=symbol)
    if side in {"BUY", "SELL"}:
        qs = qs.filter(side=side)

    start_dt = _parse_dt(start)
    end_dt   = _parse_dt(end)
    if start_dt:
        qs = qs.filter(exit_time__gte=start_dt)
    if end_dt:
        if len(end) == 10:
            qs = qs.filter(exit_time__lt=_parse_dt(end) + timezone.timedelta(days=1))
        else:
            qs = qs.filter(exit_time__lte=end_dt)

    qs = qs.annotate(day=TruncDate("exit_time")).values("day") \
           .annotate(pnl=Sum(ExpressionWrapper(PNL_EXPR, output_field=DecimalField(max_digits=16, decimal_places=2)))) \
           .order_by("day")

    # return both labels and values, and also the signed values for shadow coloring
    labels = [row["day"].isoformat() for row in qs]
    values = [float(row["pnl"] or 0) for row in qs]
    return JsonResponse({"labels": labels, "values": values})


@login_required
def api_symbol_pnl(request):
    qs = Trade.objects.filter(owner=request.user, exit_price__isnull=False)

    # same filters; aggregating by symbol after filters
    symbol = (request.GET.get("symbol") or "").strip()
    side   = (request.GET.get("side") or "").strip().upper()
    start  = (request.GET.get("start") or "").strip()
    end    = (request.GET.get("end") or "").strip()

    if symbol:
        qs = qs.filter(symbol__icontains=symbol)
    if side in {"BUY", "SELL"}:
        qs = qs.filter(side=side)

    start_dt = _parse_dt(start)
    end_dt   = _parse_dt(end)
    if start_dt:
        qs = qs.filter(exit_time__gte=start_dt)
    if end_dt:
        if len(end) == 10:
            qs = qs.filter(exit_time__lt=_parse_dt(end) + timezone.timedelta(days=1))
        else:
            qs = qs.filter(exit_time__lte=end_dt)

    qs = qs.values("symbol").annotate(
        pnl=Sum(ExpressionWrapper(PNL_EXPR, output_field=DecimalField(max_digits=16, decimal_places=2)))
    ).order_by("symbol")

    return JsonResponse({
        "labels": [row["symbol"] for row in qs],
        "values": [float(row["pnl"] or 0) for row in qs],
    })




@login_required
def trades_create(request):
    if request.method == "POST":
        form = TradeForm(request.POST, user=request.user)
        if form.is_valid():
            trade = form.save(commit=False)
            trade.owner = request.user
            trade.save()
            messages.success(request, "Trade created successfully.")
            return redirect("trades_list")
    else:
        form = TradeForm(user=request.user)
    return render(request, "trades/create.html", {"form": form})


@login_required
def trades_edit(request, pk):
    trade = get_object_or_404(Trade, pk=pk, owner=request.user)
    if request.method == "POST":
        form = TradeForm(request.POST, instance=trade)
        if form.is_valid():
            form.save()
            messages.success(request, "Trade updated successfully.")
            return redirect("trades_list")
    else:
        form = TradeForm(instance=trade)
    return render(request, "trades/edit.html", {"form": form, "trade": trade})


@login_required
def trades_delete(request, pk):
    trade = get_object_or_404(Trade, pk=pk, owner=request.user)
    if request.method == "POST":
        trade.delete()
        from django.contrib import messages
        messages.warning(request, "Trade deleted.")
        return redirect("trades_list")
    return render(request, "trades/delete_confirm.html", {"trade": trade})


@login_required
def dashboard(request):
    # Keep this for backward-compatibility; send users to the unified Home.
    return redirect("home")


@login_required
def profile(request):
    settings_obj, _ = UserTradeSettings.objects.get_or_create(user=request.user)

    if request.method == "POST":
        profile_form = ProfileForm(request.POST, instance=request.user)
        settings_form = UserTradeSettingsForm(request.POST, instance=settings_obj)

        ok = True
        if profile_form.is_valid():
            profile_form.save()
            messages.success(request, "Account details updated.")
        else:
            ok = False

        if settings_form.is_valid():
            settings_form.save()
            messages.success(request, "Trading defaults saved.")
        else:
            ok = False

        if ok:
            return redirect("profile")
    else:
        profile_form = ProfileForm(instance=request.user)
        settings_form = UserTradeSettingsForm(instance=settings_obj)

    return render(request, "profile.html", {
        "profile_form": profile_form,
        "settings_form": settings_form,
        "has_password": request.user.has_usable_password(),
    })



@login_required
def trades_list(request):
    qs = Trade.objects.filter(owner=request.user)

    # filters from querystring
    symbol = (request.GET.get("symbol") or "").strip()
    side   = (request.GET.get("side") or "").strip().upper()
    start  = (request.GET.get("start") or "").strip()  # YYYY-MM-DD or YYYY-MM-DDTHH:MM[:SS]
    end    = (request.GET.get("end") or "").strip()

    if symbol:
        qs = qs.filter(symbol__icontains=symbol)
    if side in {"BUY", "SELL"}:
        qs = qs.filter(side=side)

    start_dt = _parse_dt(start)
    end_dt   = _parse_dt(end)

    if start_dt:
        qs = qs.filter(entry_time__gte=start_dt)
    if end_dt:
        # if end is just a date (length 10), treat as inclusive end-of-day
        if len(end) == 10:
            qs = qs.filter(entry_time__lt=end_dt + timezone.timedelta(days=1))
        else:
            qs = qs.filter(entry_time__lte=end_dt)

    qs = _annotate_pnl(qs).order_by("-entry_time")

    paginator = Paginator(qs, 25)
    page_obj = paginator.get_page(request.GET.get("page") or 1)

    context = {
        "trades": page_obj,
        "page_obj": page_obj,
        "filters": {"symbol": symbol, "side": side, "start": start, "end": end},
    }
    return render(request, "trades/list.html", context)


@login_required
def trades_import(request):
    context = {}
    if request.method == "POST":
        form = TradesImportForm(request.POST, request.FILES)
        if form.is_valid():
            f = request.FILES["file"]
            dry_run = form.cleaned_data["dry_run"]

            rows = []
            errors = []
            # --- CSV ---
            if f.name.lower().endswith(".csv"):
                text = TextIOWrapper(f.file, encoding="utf-8", errors="replace")
                reader = csv.DictReader(text)
                headers = [h.strip() for h in reader.fieldnames or []]
                # allow extra columns like id/pnl; we only require our set to be present
                missing = [c for c in EXPECTED if c not in headers]
                if missing:
                    errors.append(f"Missing required columns in CSV: {', '.join(missing)}")
                else:
                    for i, row in enumerate(reader, start=2):  # header is line 1
                        rows.append((i, row))

            # --- XLSX ---
            elif f.name.lower().endswith(".xlsx"):
                if not openpyxl:
                    errors.append("openpyxl not installed in the container.")
                else:
                    wb = openpyxl.load_workbook(f, read_only=True, data_only=True)
                    ws = wb.active
                    headers = [str(c.value).strip() if c.value is not None else "" for c in next(ws.rows)]
                    missing = [c for c in EXPECTED if c not in headers]
                    if missing:
                        errors.append(f"Missing required columns in XLSX: {', '.join(missing)}")
                    else:
                        idx = {h: headers.index(h) for h in headers}
                        for r_i, r in enumerate(ws.iter_rows(min_row=2), start=2):
                            row = {h: (r[idx[h]].value if h in idx else None) for h in headers}
                            # cast all cell values to string except numbers/dates we’ll parse
                            for k, v in row.items():
                                if isinstance(v, str):
                                    row[k] = v.strip()
                            rows.append((r_i, row))
            else:
                errors.append("Unsupported file type. Please upload .csv or .xlsx.")

            parsed = []
            for line_no, row in rows:
                # map/clean
                symbol = (row.get("symbol") or "").strip().upper()
                side   = (row.get("side") or "").strip().upper()
                q      = _coerce_decimal(row.get("quantity"))
                price  = _coerce_decimal(row.get("price"))
                exitp  = _coerce_decimal(row.get("exit_price"))
                notes  = (row.get("notes") or "").strip()

                # dates: if xlsx gave Python datetimes, accept them
                et = row.get("entry_time")
                xt = row.get("exit_time")
                entry_time = et if isinstance(et, datetime) else _coerce_dt_any(row.get("entry_time"))
                exit_time  = xt if isinstance(xt, datetime) else _coerce_dt_any(row.get("exit_time"))

                row_errs = []
                if not symbol:
                    row_errs.append("symbol required")
                if side not in {"BUY","SELL"}:
                    row_errs.append("side must be BUY or SELL")
                if q is None:
                    row_errs.append("quantity required")
                if price is None:
                    row_errs.append("price required")
                if not entry_time:
                    row_errs.append("entry_time required")

                parsed.append({
                    "line": line_no,
                    "data": {
                        "symbol": symbol,
                        "side": side,
                        "quantity": q,
                        "price": price,
                        "entry_time": entry_time,
                        "exit_price": exitp,
                        "exit_time": exit_time,
                        "notes": notes,
                    },
                    "errors": row_errs,
                })

            context = {
                "form": form,
                "preview": parsed,
                "has_errors": any(p["errors"] for p in parsed) or bool(errors),
                "file_errors": errors,
                "count_ok": sum(1 for p in parsed if not p["errors"]),
                "count_total": len(parsed),
            }

            # commit if no errors and not a dry run
            if not context["has_errors"] and not dry_run:
                created = 0
                for p in parsed:
                    Trade.objects.create(owner=request.user, **p["data"])
                    created += 1
                messages.success(request, f"Imported {created} trades.")
                return redirect("trades_list")

            return render(request, "trades/import.html", context)

    else:
        form = TradesImportForm()
    return render(request, "trades/import.html", {"form": form})


@login_required
def trades_export_csv(request):
    qs = Trade.objects.filter(owner=request.user)

    # same filters as trades_list
    symbol = (request.GET.get("symbol") or "").strip()
    side   = (request.GET.get("side") or "").strip().upper()
    start  = (request.GET.get("start") or "").strip()
    end    = (request.GET.get("end") or "").strip()

    if symbol:
        qs = qs.filter(symbol__icontains=symbol)
    if side in {"BUY", "SELL"}:
        qs = qs.filter(side=side)

    start_dt = _parse_dt(start)
    end_dt   = _parse_dt(end)
    if start_dt:
        qs = qs.filter(entry_time__gte=start_dt)
    if end_dt:
        if len(end) == 10:
            qs = qs.filter(entry_time__lt=end_dt + timezone.timedelta(days=1))
        else:
            qs = qs.filter(entry_time__lte=end_dt)

    qs = _annotate_pnl(qs).order_by("-entry_time")

    # stream CSV
    resp = HttpResponse(content_type="text/csv")
    resp["Content-Disposition"] = 'attachment; filename="trades_export.csv"'
    w = csv.writer(resp)
    w.writerow(["id","entry_time","symbol","side","quantity","price","exit_price","exit_time","pnl","notes"])
    for t in qs:
        w.writerow([
            t.id,
            t.entry_time.isoformat(timespec="seconds"),
            t.symbol,
            t.side,
            t.quantity,
            t.price,
            "" if t.exit_price is None else t.exit_price,
            "" if not t.exit_time else t.exit_time.isoformat(timespec="seconds"),
            "" if t.pnl_value is None else f"{t.pnl_value:.2f}",
            (t.notes or "").replace("\r", " ").replace("\n", " "),
        ])
    return resp


class IsOwnerOrReadOnly(permissions.BasePermission):
    def has_object_permission(self, request, view, obj):
        if request.method in permissions.SAFE_METHODS:
            return obj.owner == request.user


class TradeViewSet(viewsets.ModelViewSet):
    serializer_class = TradeSerializer
    ordering_fields = ["entry_time", "price", "quantity"]
    search_fields = ["symbol", "notes"]
    filterset_fields = ["side", "entry_time"]
    permission_classes = [permissions.IsAuthenticated, IsOwnerOrReadOnly]

    
    def get_queryset(self):
        # Each user only sees their own trades
        return Trade.objects.filter(owner=self.request.user).order_by("-entry_time")

    def perform_create(self, serializer):
        # Auto-set the owner on create
        serializer.save(owner=self.request.user)