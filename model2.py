"""
柔性绿氨平台 V1.3.3：统一8760小时调度计算引擎。
单位：功率kW、电量kWh、氢/氨kg、储能kWh、储氢kg、成本元、LCOA元/kg。
采用8760小时物理调度 + SLSQP设备寻优；不采用大型逐时LP，以避免Web端求解时间不可控。
"""
import os
import sys
import numpy as np
import pandas as pd
from scipy.optimize import minimize
from model1 import load_resource_data
DEFAULT_COST = {
    "wind": 4000.0, "solar": 3000.0, "el": 1500.0, "bat": 1000.0,
    "tank": 300.0, "nh3": 15000.0, "grid": 0.6, "water": 4.0,
}
DEFAULT_TECH = {
    "el_eff": 50.0, "nh3_elec_req": 1.0, "nh3_h2_req": 0.177,
    "water_req": 15.0, "eta_charge": 0.95, "eta_discharge": 0.95,
    "bat_power_rate": 0.5,
}
def capital_recovery_factor(discount_rate, project_life):
    r, n = float(discount_rate), int(project_life)
    if n <= 0 or r < 0:
        raise ValueError("项目生命周期必须大于0，贴现率不能小于0。")
    return 1.0 / n if r == 0 else r * (1 + r) ** n / ((1 + r) ** n - 1)
def validate_profiles(cf_wind, cf_solar):
    w, s = np.asarray(cf_wind, float).reshape(-1), np.asarray(cf_solar, float).reshape(-1)
    if len(w) != 8760 or len(s) != 8760:
        raise ValueError(f"风光数据必须各有8760小时，当前风电{len(w)}条、光伏{len(s)}条。")
    if not np.all(np.isfinite(w)) or not np.all(np.isfinite(s)):
        raise ValueError("风光资源数据存在空值或非数值。")
    if np.any(w < 0) or np.any(s < 0) or w.max() <= 0 or s.max() <= 0:
        raise ValueError("风光资源数据不能为负数，且风、光曲线均须有正出力。")
    return w, s
def select_maintenance_month(wind_kw, solar_kw, cf_wind, cf_solar):
    w, s = validate_profiles(cf_wind, cf_solar)
    p = float(wind_kw) * w + float(solar_kw) * s
    hrs = np.array([31,28,31,30,31,30,31,31,30,31,30,31]) * 24
    starts = np.r_[0, np.cumsum(hrs)]
    monthly = [p[starts[m]:starts[m+1]].sum() for m in range(12)]
    month = int(np.argmin(monthly))
    mask = np.zeros(8760, dtype=bool)
    mask[starts[month]:starts[month+1]] = True
    return month + 1, mask
def simulate_system(caps, wind_kw, solar_kw, cf_wind, cf_solar,
                    cost=None, tech=None, discount_rate=0.08, project_life=20,
                    om_rate=0.02, maintenance_month=None, max_state_cycles=6,
                    return_series=False, full_green_h2=False):
    """8760小时逐时调度。

    调度顺序：先按储氢库存和电解槽能力确定基础制氢功率，再由实际可获得的
    氢气量确定合成氨产量；随后按风光直供、储能放电、网电补充的顺序分配电力。

    full_green_h2=True 时，电解槽只能使用风光直供和风光充入储能后放出的电量，
    网电可以补充合成氨等非制氢负荷，但不得进入电解槽；电网不向电池充电。
    电池初始库存按年度周期稳态库存处理，年度迭代收敛后作为上年度绿电充入的
    结转库存。储氢库存按相同周期稳态方式处理，所有新增氢气均受制氢电源约束。

    单位：功率kW、电量kWh、氢/氨kg、储能kWh、储氢kg。
    """
    w, s = validate_profiles(cf_wind, cf_solar)
    cost, tech = {**DEFAULT_COST, **(cost or {})}, {**DEFAULT_TECH, **(tech or {})}
    cap_el, cap_bat, cap_tank, cap_nh3 = map(float, caps)
    wind_kw, solar_kw = float(wind_kw), float(solar_kw)
    if min(cap_el, cap_bat, cap_tank, cap_nh3, wind_kw, solar_kw) < 0:
        raise ValueError("风光装机和设备规模不能为负数。")

    el_eff = float(tech["el_eff"])
    nh3_elec = float(tech["nh3_elec_req"])
    h2_req = float(tech["nh3_h2_req"])
    water_req = float(tech["water_req"])
    eta_ch, eta_dis = float(tech["eta_charge"]), float(tech["eta_discharge"])
    bat_rate = float(tech["bat_power_rate"])
    if el_eff <= 0 or h2_req <= 0 or nh3_elec < 0 or water_req < 0:
        raise ValueError("制氢电耗、氨耗氢、制氨电耗或水耗参数不合理。")
    if not (0 < eta_ch <= 1 and 0 < eta_dis <= 1 and bat_rate > 0):
        raise ValueError("电池充放电效率必须在(0,1]，功率倍率必须大于0。")

    p_wind = wind_kw * w
    p_solar = solar_kw * s
    p_green = p_wind + p_solar
    if maintenance_month is None:
        maintenance_month, maintenance_mask = select_maintenance_month(wind_kw, solar_kw, w, s)
    else:
        maintenance_month = int(maintenance_month)
        if not 1 <= maintenance_month <= 12:
            raise ValueError("检修月份必须为1至12月。")
        hrs = np.array([31, 28, 31, 30, 31, 30, 31, 31, 30, 31, 30, 31]) * 24
        starts = np.r_[0, np.cumsum(hrs)]
        maintenance_mask = np.zeros(8760, dtype=bool)
        maintenance_mask[starts[maintenance_month - 1]:starts[maintenance_month]] = True

    bat_power_max = bat_rate * cap_bat
    bat_soc, tank_soc = 0.5 * cap_bat, 0.5 * cap_tank
    converged = False
    final = None
    inventory_tolerance = 1e-7

    sum_keys = (
        "nh3", "h2", "h2_cons", "el_power", "nh3_power", "grid",
        "grid_to_el", "grid_to_nh3", "green_to_el", "green_to_nh3",
        "battery_to_el", "battery_to_nh3", "bat_ch", "bat_dis",
        "curtail", "green_to_battery",
    )
    series_keys = (
        "wind", "solar", "el", "nh3_power", "nh3_prod", "grid",
        "grid_to_el", "grid_to_nh3", "green_to_el", "green_to_nh3",
        "battery_to_el", "battery_to_nh3", "bat_ch", "bat_dis",
        "bat_soc", "tank_soc", "h2_prod", "h2_cons", "curtail",
        "load", "bus_residual",
    )

    for cycle in range(max(1, int(max_state_cycles))):
        start_bat, start_tank = bat_soc, tank_soc
        sums = {k: 0.0 for k in sum_keys}
        max_bus_error = 0.0
        max_h2_step_error = 0.0
        min_tank_soc = float("inf")
        max_tank_soc = 0.0
        min_bat_soc = float("inf")
        max_bat_soc = 0.0
        arrays = {k: np.zeros(8760) for k in series_keys} if return_series else None

        for t in range(8760):
            wind_gen = float(p_wind[t])
            solar_gen = float(p_solar[t])
            green = wind_gen + solar_gen
            charge = discharge = grid = curtail = 0.0
            p_el = p_nh3 = nh3_rate = h2_prod = h2_cons = 0.0
            grid_to_el = grid_to_nh3 = 0.0
            green_to_el = green_to_nh3 = 0.0
            battery_to_el = battery_to_nh3 = 0.0

            if maintenance_mask[t]:
                # 检修期间工艺负荷停运，仅将风光余电用于电池充电。
                charge = min(
                    green,
                    bat_power_max,
                    max(0.0, (cap_bat - bat_soc) / eta_ch) if cap_bat else 0.0,
                )
                curtail = max(0.0, green - charge)
            else:
                # 1. 先计算满足合成氨额定产量所需的基础制氢功率。
                #    只考虑当小时可用储氢和电解槽产氢，不预先锁定实际氨产量。
                target_h2_for_nh3 = cap_nh3 * h2_req
                h2_make_needed = max(0.0, target_h2_for_nh3 - tank_soc)
                p_el_needed = min(cap_el, h2_make_needed * el_eff)

                # 2. 全绿电模式下，电解槽功率只能由风光直供和已有电池库存支撑。
                #    电池最大可放电功率按期初SOC计算，禁止把当小时充电量即时再放出。
                max_battery_discharge = min(
                    bat_power_max,
                    max(0.0, bat_soc * eta_dis),
                )
                if full_green_h2:
                    p_el_base = min(p_el_needed, green + max_battery_discharge)
                else:
                    p_el_base = p_el_needed

                # 3. 依据实际可用氢气量反推当小时真实合成氨产量。
                h2_available_for_nh3 = tank_soc + p_el_base / el_eff
                nh3_rate = min(cap_nh3, h2_available_for_nh3 / h2_req)
                h2_cons = nh3_rate * h2_req
                p_nh3 = nh3_rate * nh3_elec

                # 4. 基础电解槽负荷：风光优先，随后使用绿电充入的电池，最后才允许网电。
                green_to_el_base = min(p_el_base, green)
                green_left = max(0.0, green - green_to_el_base)
                el_deficit = max(0.0, p_el_base - green_to_el_base)
                battery_to_el = min(el_deficit, max_battery_discharge)
                grid_to_el = max(0.0, el_deficit - battery_to_el)
                battery_discharge_left = max(0.0, max_battery_discharge - battery_to_el)

                # 5. 合成氨用电：使用剩余风光电和剩余电池放电能力，缺口由网电补充。
                green_to_nh3 = min(p_nh3, green_left)
                green_left = max(0.0, green_left - green_to_nh3)
                nh3_power_deficit = max(0.0, p_nh3 - green_to_nh3)
                battery_to_nh3 = min(nh3_power_deficit, battery_discharge_left)
                grid_to_nh3 = max(0.0, nh3_power_deficit - battery_to_nh3)

                # 6. 剩余风光电可用于额外制氢并存入储氢罐；不使用网电或电池为此额外制氢。
                tank_after_base = tank_soc + p_el_base / el_eff - h2_cons
                if tank_after_base < -1e-6:
                    raise RuntimeError(
                        f"第{t + 1}小时氢气库存出现负值（{tank_after_base:.8f}kg），调度逻辑异常。"
                    )
                tank_after_base = max(0.0, tank_after_base)
                tank_free = max(0.0, cap_tank - tank_after_base)
                p_el_extra = min(
                    max(0.0, cap_el - p_el_base),
                    tank_free * el_eff,
                    green_left,
                )
                green_left = max(0.0, green_left - p_el_extra)
                p_el = p_el_base + p_el_extra
                h2_prod = p_el / el_eff
                green_to_el = green_to_el_base + p_el_extra

                # 7. 余下风光电充电，电网不向电池充电；未能利用部分计入弃电。
                discharge = battery_to_el + battery_to_nh3
                grid = grid_to_el + grid_to_nh3
                charge = min(
                    green_left,
                    bat_power_max,
                    max(0.0, (cap_bat - bat_soc) / eta_ch) if cap_bat else 0.0,
                )
                curtail = max(0.0, green_left - charge)

                tank_before_dispatch = tank_soc
                next_tank_soc = tank_before_dispatch + h2_prod - h2_cons
                if next_tank_soc < -1e-6 or next_tank_soc > cap_tank + 1e-6:
                    raise RuntimeError(
                        f"第{t + 1}小时储氢库存越界：{next_tank_soc:.8f}kg，"
                        f"允许范围0至{cap_tank:.8f}kg。"
                    )
                tank_soc = min(cap_tank, max(0.0, next_tank_soc))
                h2_step_error = abs(tank_before_dispatch + h2_prod - h2_cons - tank_soc)
                max_h2_step_error = max(max_h2_step_error, h2_step_error)

                next_bat_soc = bat_soc + charge * eta_ch - discharge / eta_dis
                if next_bat_soc < -1e-6 or next_bat_soc > cap_bat + 1e-6:
                    raise RuntimeError(
                        f"第{t + 1}小时电池SOC越界：{next_bat_soc:.8f}kWh，"
                        f"允许范围0至{cap_bat:.8f}kWh。"
                    )
                bat_soc = min(cap_bat, max(0.0, next_bat_soc))


            # 检修时无氢气生产和消耗，库存保持不变。
            if maintenance_mask[t]:
                next_bat_soc = bat_soc + charge * eta_ch
                if next_bat_soc > cap_bat + 1e-6:
                    raise RuntimeError(f"第{t + 1}小时电池SOC超过额定容量。")
                bat_soc = min(cap_bat, max(0.0, next_bat_soc))

            residual = (
                green + grid + discharge
                - p_el - p_nh3 - charge - curtail
            )
            max_bus_error = max(max_bus_error, abs(residual))

            sums["nh3"] += nh3_rate
            sums["h2"] += h2_prod
            sums["h2_cons"] += h2_cons
            sums["el_power"] += p_el
            sums["nh3_power"] += p_nh3
            sums["grid"] += grid
            sums["grid_to_el"] += grid_to_el
            sums["grid_to_nh3"] += grid_to_nh3
            sums["green_to_el"] += green_to_el
            sums["green_to_nh3"] += green_to_nh3
            sums["battery_to_el"] += battery_to_el
            sums["battery_to_nh3"] += battery_to_nh3
            sums["bat_ch"] += charge
            sums["bat_dis"] += discharge
            sums["curtail"] += curtail
            sums["green_to_battery"] += charge

            min_tank_soc = min(min_tank_soc, tank_soc)
            max_tank_soc = max(max_tank_soc, tank_soc)
            min_bat_soc = min(min_bat_soc, bat_soc)
            max_bat_soc = max(max_bat_soc, bat_soc)

            if arrays is not None:
                arrays["wind"][t], arrays["solar"][t] = wind_gen, solar_gen
                arrays["el"][t], arrays["nh3_power"][t] = p_el, p_nh3
                arrays["nh3_prod"][t], arrays["grid"][t] = nh3_rate, grid
                arrays["grid_to_el"][t], arrays["grid_to_nh3"][t] = grid_to_el, grid_to_nh3
                arrays["green_to_el"][t], arrays["green_to_nh3"][t] = green_to_el, green_to_nh3
                arrays["battery_to_el"][t], arrays["battery_to_nh3"][t] = battery_to_el, battery_to_nh3
                arrays["bat_ch"][t], arrays["bat_dis"][t] = charge, discharge
                arrays["bat_soc"][t], arrays["tank_soc"][t] = bat_soc, tank_soc
                arrays["h2_prod"][t], arrays["h2_cons"][t] = h2_prod, h2_cons
                arrays["curtail"][t] = curtail
                arrays["load"][t] = p_el + p_nh3 + charge
                arrays["bus_residual"][t] = residual

        delta_bat = bat_soc - start_bat
        delta_tank = tank_soc - start_tank
        final = (
            sums, arrays, start_bat, start_tank, bat_soc, tank_soc,
            delta_bat, delta_tank, max_bus_error, max_h2_step_error,
            min_tank_soc, max_tank_soc, min_bat_soc, max_bat_soc,
        )
        if (
            abs(delta_bat) <= max(1e-3, cap_bat * 1e-4)
            and abs(delta_tank) <= max(1e-3, cap_tank * 1e-4)
        ):
            converged = True
            break

    (
        sums, arrays, start_bat, start_tank, end_bat, end_tank,
        delta_bat, delta_tank, max_bus_error, max_h2_step_error,
        min_tank_soc, max_tank_soc, min_bat_soc, max_bat_soc,
    ) = final
    nh3_total, h2_total = sums["nh3"], sums["h2"]
    water_tons = h2_total * water_req / 1000.0
    grid_buy = sums["grid"]
    el_power, nh3_power = sums["el_power"], sums["nh3_power"]
    system_total = el_power + nh3_power
    grid_rate = grid_buy / system_total if system_total > 0 else 0.0
    wind_total = float(p_wind.sum())
    solar_total = float(p_solar.sum())
    p_green_total = wind_total + solar_total
    curtailment = sums["curtail"]
    curtail_rate = curtailment / p_green_total if p_green_total > 0 else 1.0
    bat_chg, bat_dis = sums["bat_ch"], sums["bat_dis"]
    battery_loss = bat_chg - bat_dis - delta_bat

    # 精确统计网电进入电解槽的电量，不再用“网购电量-制氨电量”间接估算。
    grid_to_h2 = sums["grid_to_el"]
    h2_green_compliant = grid_to_h2 <= max(1e-6, el_power * 1e-9)
    h2_green_ratio_lower = max(0.0, min(1.0, 1.0 - grid_to_h2 / max(el_power, 1.0)))

    energy_in = p_green_total + grid_buy
    energy_out = el_power + nh3_power + curtailment + battery_loss + delta_bat
    balance_diff = abs(energy_in - energy_out)
    h2_balance_diff = abs(h2_total - sums["h2_cons"] - delta_tank)
    capex = (
        wind_kw * cost["wind"] + solar_kw * cost["solar"]
        + cap_el * cost["el"] + cap_bat * cost["bat"]
        + cap_tank * cost["tank"] + cap_nh3 * cost["nh3"]
    )
    crf = capital_recovery_factor(discount_rate, project_life)
    annualized_capex = capex * crf
    annual_om = capex * om_rate
    annual_grid_cost = grid_buy * cost["grid"]
    annual_water_cost = water_tons * cost["water"]
    annual_cost = annualized_capex + annual_om + annual_grid_cost + annual_water_cost
    lcoa = annual_cost / nh3_total if nh3_total > 0 else float("inf")

    stats = {
        "wind_kw": wind_kw, "solar_kw": solar_kw,
        "cap_el": cap_el, "cap_bat": cap_bat, "cap_tank": cap_tank, "cap_nh3": cap_nh3,
        "nh3_total": nh3_total, "h2_total": h2_total, "h2_consumption": sums["h2_cons"],
        "water_tons": water_tons, "grid_buy": grid_buy,
        "grid_to_el": grid_to_h2, "grid_to_h2_upper": grid_to_h2,
        "grid_to_nh3": sums["grid_to_nh3"],
        "green_to_el": sums["green_to_el"], "green_to_nh3": sums["green_to_nh3"],
        "battery_to_el": sums["battery_to_el"], "battery_to_nh3": sums["battery_to_nh3"],
        "green_to_battery": sums["green_to_battery"], "grid_to_battery": 0.0,
        "system_total_consumption": system_total, "grid_rate": grid_rate,
        "curtailment": curtailment, "curtail_rate": curtail_rate,
        "wind_total": wind_total, "solar_total": solar_total,
        "p_green_total": p_green_total, "el_power": el_power, "nh3_power": nh3_power,
        "full_green_h2": bool(full_green_h2),
        "h2_green_compliant": h2_green_compliant,
        "h2_green_ratio_lower": h2_green_ratio_lower,
        "bat_chg": bat_chg, "bat_dis": bat_dis, "battery_loss": battery_loss,
        "battery_soc_start": start_bat, "battery_soc_end": end_bat,
        "tank_soc_start": start_tank, "tank_soc_end": end_tank,
        "battery_cycle_delta": delta_bat, "tank_cycle_delta": delta_tank,
        "min_battery_soc": min_bat_soc, "max_battery_soc": max_bat_soc,
        "min_tank_soc": min_tank_soc, "max_tank_soc": max_tank_soc,
        "state_cycles_converged": converged, "state_cycles_used": cycle + 1,
        "energy_in": energy_in, "energy_out": energy_out, "balance_diff": balance_diff,
        "h2_balance_diff": h2_balance_diff,
        "max_power_balance_error": max_bus_error,
        "max_h2_step_balance_error": max_h2_step_error,
        "maintenance_month": maintenance_month, "m_month": maintenance_month,
        "m_start": int(np.flatnonzero(maintenance_mask)[0]),
        "m_end": int(np.flatnonzero(maintenance_mask)[-1] + 1),
        "capex_total": capex, "annualized_capex": annualized_capex,
        "annual_om_cost": annual_om, "annual_grid_cost": annual_grid_cost,
        "annual_water_cost": annual_water_cost, "annual_cost": annual_cost, "lcoa": lcoa,
    }
    if return_series:
        stats.update({
            "arr_p_wind": arrays["wind"], "arr_p_solar": arrays["solar"],
            "arr_p_green": p_green, "arr_p_el": arrays["el"],
            "arr_p_nh3": arrays["nh3_power"], "arr_nh3_prod": arrays["nh3_prod"],
            "arr_grid_buy": arrays["grid"],
            "arr_grid_to_el": arrays["grid_to_el"],
            "arr_grid_to_nh3": arrays["grid_to_nh3"],
            "arr_green_to_el": arrays["green_to_el"],
            "arr_green_to_nh3": arrays["green_to_nh3"],
            "arr_battery_to_el": arrays["battery_to_el"],
            "arr_battery_to_nh3": arrays["battery_to_nh3"],
            "arr_curtail": arrays["curtail"],
            "arr_bat_soc": arrays["bat_soc"], "arr_tank_soc": arrays["tank_soc"],
            "arr_bat_dis": arrays["bat_dis"], "arr_bat_chg": arrays["bat_ch"],
            "arr_h2_prod": arrays["h2_prod"], "arr_h2_cons": arrays["h2_cons"],
            "arr_load": arrays["load"],
            "arr_power_balance_residual": arrays["bus_residual"],
        })
    return stats

def _constraint_values(stats, target_ton, max_grid_rate, max_curtail_rate, full_green_h2=False):
    target_kg = target_ton * 1000.0
    values = [
        max_grid_rate - stats["grid_rate"],
        max_curtail_rate - stats["curtail_rate"],
        (stats["nh3_total"] - target_kg) / max(target_kg, 1.0),
        0.005 - abs(stats["battery_cycle_delta"]) / max(stats["cap_bat"], 1.0),
        0.005 - abs(stats["tank_cycle_delta"]) / max(stats["cap_tank"], 1.0),
        1e-7 - stats["balance_diff"] / max(stats["energy_in"], 1.0),
        1e-8 - stats["h2_balance_diff"] / max(stats["h2_total"], 1.0),
        1e-4 - stats["max_power_balance_error"],
    ]
    if full_green_h2:
        values.append(1e-9 - stats["grid_to_el"] / max(stats["el_power"], 1.0))
    return np.array(values, dtype=float)
def optimize_engineering_scale(opt_wind_kw, opt_solar_kw, cf_wind, cf_solar,
                               target_nh3_ton, max_grid_rate, max_curtail_rate,
                               cost=None, tech=None, discount_rate=0.08,
                               project_life=20, om_rate=0.02,
                               equipment_bounds=None, return_series=True,
                               full_green_h2=False, maintenance_month=None):
    """固定模块一风光规模，优化电解槽、储能、储氢、合成氨四项设备规模。"""
    cost, tech = {**DEFAULT_COST, **(cost or {})}, {**DEFAULT_TECH, **(tech or {})}
    if target_nh3_ton <= 0:
        raise ValueError("目标年产绿氨量必须大于0吨/年。")
    if equipment_bounds is None:
        equipment_bounds = [(10000,300000),(0,500000),(1000,200000),(100,50000)]
    if maintenance_month is None:
        _, maint = select_maintenance_month(opt_wind_kw, opt_solar_kw, cf_wind, cf_solar)
    else:
        hrs = np.array([31,28,31,30,31,30,31,31,30,31,30,31]) * 24
        starts = np.r_[0, np.cumsum(hrs)]
        maint = np.zeros(8760, dtype=bool)
        mm = int(maintenance_month)
        maint[starts[mm-1]:starts[mm]] = True
    op_hours = 8760 - int(maint.sum())
    q0 = np.clip(target_nh3_ton * 1000 / op_hours * 1.08,
                 equipment_bounds[3][0], equipment_bounds[3][1])
    el0 = np.clip(q0 * tech["nh3_h2_req"] * tech["el_eff"] * 1.2,
                  equipment_bounds[0][0], equipment_bounds[0][1])
    bat0 = np.clip(opt_wind_kw * 0.05 * 2,
                   equipment_bounds[1][0], equipment_bounds[1][1])
    tank0 = np.clip(q0 * tech["nh3_h2_req"] * 24,
                    equipment_bounds[2][0], equipment_bounds[2][1])
    starts = [
        np.array([el0,bat0,tank0,q0]),
        np.array([min(el0*1.5,equipment_bounds[0][1]),
                  min(max(bat0*1.5,equipment_bounds[1][0]),equipment_bounds[1][1]),
                  min(tank0*1.5,equipment_bounds[2][1]),
                  min(q0*1.15,equipment_bounds[3][1])]),
        np.array([min(el0*1.8,equipment_bounds[0][1]),
                  max(equipment_bounds[1][0],bat0*0.6),
                  min(tank0*2,equipment_bounds[2][1]),
                  min(q0*1.25,equipment_bounds[3][1])]),
        np.array([equipment_bounds[0][1], equipment_bounds[1][0],
                  equipment_bounds[2][1],
                  np.clip(max(q0*1.5, target_nh3_ton*1000/op_hours*1.5),
                          equipment_bounds[3][0], equipment_bounds[3][1])]),
        np.array([equipment_bounds[0][1], equipment_bounds[1][1],
                  equipment_bounds[2][1], equipment_bounds[3][1]]),
    ]
    cache = {}
    def evaluate(x, cycles=None):
        if cycles is None:
            cycles = 8 if full_green_h2 else 4
        key = tuple(np.round(x, 3))
        if key not in cache:
            cache[key] = simulate_system(
                x,opt_wind_kw,opt_solar_kw,cf_wind,cf_solar,cost,tech,
                discount_rate,project_life,om_rate,maintenance_month=maintenance_month,
                max_state_cycles=cycles, return_series=False, full_green_h2=full_green_h2)
        return cache[key]
    def obj(x):
        v = evaluate(x)["lcoa"]
        return v if np.isfinite(v) else 1e30
    def cons(x):
        return _constraint_values(evaluate(x),target_nh3_ton,max_grid_rate,max_curtail_rate,full_green_h2)
    candidates, messages = [], []
    for x0 in starts:
        res = minimize(obj,x0,method="SLSQP",bounds=equipment_bounds,
                       constraints=[{"type":"ineq","fun":cons}],
                       options={"maxiter":160,"ftol":1e-7,"disp":False})
        messages.append(str(res.message))
        st = simulate_system(res.x,opt_wind_kw,opt_solar_kw,cf_wind,cf_solar,
                             cost,tech,discount_rate,project_life,om_rate,
                             maintenance_month=maintenance_month,
                             max_state_cycles=(12 if full_green_h2 else 8),return_series=False, full_green_h2=full_green_h2)
        if np.all(_constraint_values(st,target_nh3_ton,max_grid_rate,max_curtail_rate,full_green_h2)>=-1e-5):
            candidates.append((st["lcoa"],res.x.copy(),res,st))
    if not candidates:
        raise ValueError(
            "当前风光资源、设备边界和运行约束下未找到可行方案。"
            f"目标年产量{target_nh3_ton:.2f}吨；下网电率上限{max_grid_rate:.2%}；"
            f"弃电率上限{max_curtail_rate:.2%}。优化器信息：{' | '.join(messages)}。"
            "请检查风光装机规模、设备边界及约束设置。"
            + (" 当前已启用‘全绿电制氢’约束。" if full_green_h2 else ""))
    candidates.sort(key=lambda z:z[0])
    _,best_x,best_res,_=candidates[0]
    final_stats=simulate_system(best_x,opt_wind_kw,opt_solar_kw,cf_wind,cf_solar,
                                cost,tech,discount_rate,project_life,om_rate,
                                maintenance_month=maintenance_month,
                                max_state_cycles=(14 if full_green_h2 else 10),return_series=return_series, full_green_h2=full_green_h2)
    return best_x,final_stats,best_res.success,best_res.message
def optimize_verification_ratio(cf_wind,cf_solar,fixed_caps,original_wind_kw,
                                original_solar_kw,target_nh3_ton,max_grid_rate,
                                max_curtail_rate,cost=None,tech=None,
                                discount_rate=0.08,project_life=20,om_rate=0.02,
                                wind_bounds=(10000,300000),solar_bounds=(0,200000),
                                return_series=True, maintenance_month=None,
                                full_green_h2=False):
    """固定模块二设备规模，反向优化风光装机；检修月份沿用模块二确定的月份。"""
    cost,tech={**DEFAULT_COST,**(cost or {})},{**DEFAULT_TECH,**(tech or {})}
    if maintenance_month is None:
        month,_=select_maintenance_month(original_wind_kw,original_solar_kw,cf_wind,cf_solar)
    else:
        month=int(maintenance_month)
    starts=[
        np.array([original_wind_kw,original_solar_kw],float),
        np.array([(wind_bounds[0]+wind_bounds[1])/2,(solar_bounds[0]+solar_bounds[1])/2]),
        np.array([wind_bounds[1]*0.8,solar_bounds[1]*0.8]),
    ]
    starts=[np.clip(x,[wind_bounds[0],solar_bounds[0]],[wind_bounds[1],solar_bounds[1]]) for x in starts]
    cache={}
    def evaluate(x,cycles=None):
        if cycles is None:
            cycles = 8 if full_green_h2 else 4
        key=tuple(np.round(x,2))
        if key not in cache:
            cache[key]=simulate_system(fixed_caps,x[0],x[1],cf_wind,cf_solar,
                                       cost,tech,discount_rate,project_life,om_rate,
                                       maintenance_month=month,max_state_cycles=cycles,
                                       return_series=False, full_green_h2=full_green_h2)
        return cache[key]
    def obj(x):
        v=evaluate(x)["lcoa"]
        return v if np.isfinite(v) else 1e30
    def cons(x):
        return _constraint_values(evaluate(x),target_nh3_ton,max_grid_rate,max_curtail_rate,full_green_h2)
    candidates=[]; messages=[]
    for x0 in starts:
        res=minimize(obj,x0,method="SLSQP",bounds=[wind_bounds,solar_bounds],
                     constraints=[{"type":"ineq","fun":cons}],
                     options={"maxiter":160,"ftol":1e-7,"disp":False})
        messages.append(str(res.message))
        st=simulate_system(fixed_caps,res.x[0],res.x[1],cf_wind,cf_solar,
                           cost,tech,discount_rate,project_life,om_rate,
                           maintenance_month=month,max_state_cycles=(12 if full_green_h2 else 8),return_series=False,
                           full_green_h2=full_green_h2)
        if np.all(_constraint_values(st,target_nh3_ton,max_grid_rate,max_curtail_rate,full_green_h2)>=-1e-5):
            candidates.append((st["lcoa"],res.x.copy(),res,st))
    if not candidates:
        raise ValueError("固定设备规模后，当前风光装机边界下不存在满足约束的方案。"
                         f"优化器信息：{' | '.join(messages)}。")
    candidates.sort(key=lambda z:z[0])
    _,best_x,best_res,_=candidates[0]
    final_stats=simulate_system(fixed_caps,best_x[0],best_x[1],cf_wind,cf_solar,
                                cost,tech,discount_rate,project_life,om_rate,
                                maintenance_month=month,max_state_cycles=(14 if full_green_h2 else 10),
                                return_series=return_series, full_green_h2=full_green_h2)
    return float(best_x[0]),float(best_x[1]),final_stats,best_res.success,best_res.message
def save_dispatch_result(stats,output_dir="model2_result",filename="physical_scale.xlsx",
                         target_nh3_ton=None,max_grid_rate=None,max_curtail_rate=None):
    os.makedirs(output_dir,exist_ok=True)
    summary={
        "风电装机(kW)":stats["wind_kw"],"光伏装机(kW)":stats["solar_kw"],
        "电解槽功率(kW)":stats["cap_el"],"储能容量(kWh)":stats["cap_bat"],
        "高压储氢容量(kg)":stats["cap_tank"],"合成氨产能(kg/h)":stats["cap_nh3"],
        "目标年产绿氨量(吨)":target_nh3_ton if target_nh3_ton is not None else stats["nh3_total"]/1000,
        "全年绿氨产量(吨)":stats["nh3_total"]/1000,"全年绿氢产量(吨)":stats["h2_total"]/1000,
        "全年纯水消耗(吨)":stats["water_tons"],"制氢耗电(kWh)":stats["el_power"],
        "制氨耗电(kWh)":stats["nh3_power"],"全年风电发电量(kWh)":stats["wind_total"],
        "全年光伏发电量(kWh)":stats["solar_total"],"全年风光发电量(kWh)":stats["p_green_total"],
        "全年电网购电量(kWh)":stats["grid_buy"],"网电进入电解槽(kWh)":stats.get("grid_to_el", 0.0),
        "网电进入合成氨(kWh)":stats.get("grid_to_nh3", 0.0),"绿电供给电解槽(kWh)":stats.get("green_to_el", 0.0),
        "绿电供给合成氨(kWh)":stats.get("green_to_nh3", 0.0),"全年系统总用电量(kWh)":stats["system_total_consumption"],
        "全年下网电率(%)":stats["grid_rate"]*100,
        "最大允许下网电率(%)":max_grid_rate*100 if max_grid_rate is not None else np.nan,
        "全年弃电量(kWh)":stats["curtailment"],"全年弃电率(%)":stats["curtail_rate"]*100,
        "最大允许弃电率(%)":max_curtail_rate*100 if max_curtail_rate is not None else np.nan,
        "电池充电量(kWh)":stats["bat_chg"],"电池放电量(kWh)":stats["bat_dis"],
        "电池供给电解槽(kWh)":stats.get("battery_to_el", 0.0),"电池供给合成氨(kWh)":stats.get("battery_to_nh3", 0.0),
        "网电给电池充电(kWh)":stats.get("grid_to_battery", 0.0),
        "电池损耗(kWh)":stats["battery_loss"],"电池期初库存(kWh)":stats["battery_soc_start"],
        "电池期末库存(kWh)":stats["battery_soc_end"],"储氢期初库存(kg)":stats["tank_soc_start"],
        "储氢期末库存(kg)":stats["tank_soc_end"],"电量平衡偏差(kWh)":stats["balance_diff"],
        "逐时最大电力平衡偏差(kW)":stats["max_power_balance_error"],
        "氢气物料平衡偏差(kg)":stats["h2_balance_diff"],
        "库存迭代收敛":"是" if stats["state_cycles_converged"] else "否",
        "库存迭代次数":stats["state_cycles_used"],"检修月份":stats["maintenance_month"],
        "全绿电制氢约束":"是" if stats.get("full_green_h2", False) else "否",
        "制氢绿电合规": "是" if stats.get("h2_green_compliant", False) else "否",
        "制氢绿电比例(%)": stats.get("h2_green_ratio_lower", np.nan) * 100,
        "网电进入制氢(kWh)": stats.get("grid_to_el", 0.0),
        "全绿电制氢判定口径": "电解槽用电仅由风光直供及绿电储能放电供给；网电可供非制氢负荷" if stats.get("full_green_h2", False) else "未启用全绿电制氢约束",
        "CAPEX(元)":stats["capex_total"],"年化投资(元/年)":stats["annualized_capex"],
        "年运维费(元/年)":stats["annual_om_cost"],"年网电费(元/年)":stats["annual_grid_cost"],
        "年水费(元/年)":stats["annual_water_cost"],"年总成本(元/年)":stats["annual_cost"],
        "LCOA(元/kg)":stats["lcoa"],
    }
    path=os.path.join(output_dir,filename)
    with pd.ExcelWriter(path,engine="openpyxl") as writer:
        pd.DataFrame([summary]).to_excel(writer,index=False,sheet_name="工程规模与经济指标")
        if "arr_p_green" in stats:
            pd.DataFrame({
                "小时序号":np.arange(1,8761),"风电出力(kW)":stats["arr_p_wind"],"光伏出力(kW)":stats["arr_p_solar"],"风光出力(kW)":stats["arr_p_green"],
                "电解槽耗电(kW)":stats["arr_p_el"],"合成氨耗电(kW)":stats["arr_p_nh3"],
                "合成氨产量(kg/h)":stats["arr_nh3_prod"],"电网购电(kW)":stats["arr_grid_buy"],
                "电池充电(kW)":stats["arr_bat_chg"],"电池放电(kW)":stats["arr_bat_dis"],
                "电池SOC(kWh)":stats["arr_bat_soc"],"储氢库存(kg)":stats["arr_tank_soc"],
                "氢气产量(kg/h)":stats["arr_h2_prod"],"氢气消耗(kg/h)":stats["arr_h2_cons"],
                "绿电供给电解槽(kW)":stats["arr_green_to_el"],"网电供给电解槽(kW)":stats["arr_grid_to_el"],
                "绿电供给合成氨(kW)":stats["arr_green_to_nh3"],"网电供给合成氨(kW)":stats["arr_grid_to_nh3"],
                "电池供给电解槽(kW)":stats["arr_battery_to_el"],"电池供给合成氨(kW)":stats["arr_battery_to_nh3"],
                "弃电(kW)":stats["arr_curtail"],"逐时电力平衡偏差(kW)":stats["arr_power_balance_residual"],
            }).to_excel(writer,index=False,sheet_name="8760小时调度")
    return path
if __name__=="__main__":
    try:
        target=float(os.getenv("TARGET_NH3_TON","0"))
        if target<=0: target=float(input("请输入目标年产绿氨量（吨/年）：").strip())
        grid=float(os.getenv("MAX_GRID_RATE","1.0"))
        curtail=float(os.getenv("MAX_CURTAIL_RATE","0.2"))
        cf_w,cf_s,_=load_resource_data(os.getenv("FILE_WIND","风资源.xlsx"),
                                      os.getenv("FILE_SOLAR","光资源.xlsx"))
        df=pd.read_excel("model1_result/optimal_capacity.xlsx")
        wind=float(df.loc[0,"最优风电规模(kW)"]); solar=float(df.loc[0,"最优光伏规模(kW)"])
        full_green_h2 = os.getenv("FULL_GREEN_H2", "0").strip().lower() in {"1", "true", "yes", "y", "是"}
        caps,stats,success,message=optimize_engineering_scale(
            wind,solar,cf_w,cf_s,target,grid,curtail,return_series=True,
            full_green_h2=full_green_h2)
        out=save_dispatch_result(stats,target_nh3_ton=target,max_grid_rate=grid,max_curtail_rate=curtail)
        print("设备寻优完成：",message)
        print(f"电解槽{caps[0]/1000:.2f}MW；储能{caps[1]/1000:.2f}MWh；储氢{caps[2]:.0f}kg；合成氨{caps[3]:.0f}kg/h")
        print(f"年产氨{stats['nh3_total']/1000:.2f}吨；下网电率{stats['grid_rate']:.2%}；弃电率{stats['curtail_rate']:.2%}；LCOA{stats['lcoa']:.4f}元/kg")
        print("结果文件：",out)
    except Exception as exc:
        print("模块二计算失败：",exc)
        sys.exit(1)
