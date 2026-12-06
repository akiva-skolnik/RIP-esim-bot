"""bot.py"""
import asyncio
import asyncmy
import heapq
import json
import time
import traceback
from collections import defaultdict
from datetime import datetime, timedelta
from random import randint

from . import utils
from Utils import db_utils
from Utils.constants import all_servers, gids, config_ids, countries_per_id, countries_per_server, temp_servers

MAX_ERROR_LENGTH = 10000

PRODUCT_SHEET = config_ids["product_sheet_id"]
# Only active servers (gids may still hold closed ones, which would break the monetary market loop).
servers = {server: v[0] for server, v in reversed(gids.items()) if server in all_servers}


# TODO: split into smaller functions.
async def update_buffs(server: str) -> None:
    """update buffs db"""
    print("start update_buffs", server)
    base_url = f'https://{server}.e-sim.org/'
    BUFF_SIZES = {"mili": 15, "mini": 30, "standard": 60,
                  "major": 2 * 60, "huge": 4 * 60, "exceptional": 8 * 60}
    ELIXIRS = ["jinxed", "finese", "bloodymess", "lucky"]
    base_columns = 8
    LINK, CITIZENSHIP, DMG, LAST_SEEN, PREMIUM, BUFFED_AT, DEBUFF_ENDS, TILL_CHANGE = range(base_columns)
    is_first_update = True
    while True:
        loop_start_time = time.time()
        try:
            print("Starting buffs update for", server)
            buffs_data = await utils.find_one("buffs", server) or {}
            now = utils.current_datetime()
            now_s = utils.current_datetime_str()
            last_update = buffs_data.get("Last update:", [now_s])[0]
            buffs_data.pop("Nick", None)
            buffs_data.pop("Last update:", None)

            for player_info in await utils.get_content(f"{base_url}apiOnlinePlayers.html"):
                player = json.loads(player_info)
                nick = player['login']
                profile_link = f"{base_url}profile.html?id={player['id']}"

                # Pause to comply with server request limits
                await asyncio.sleep(0.37)
                tree = await utils.get_locked_content(profile_link)
                player_details = utils.extract_player_details(profile_link, tree)

                # Update the player data if they are buffed
                if player_details.get("buffed"):
                    if nick not in buffs_data:
                        buffs_data[nick] = [profile_link, player_details['citizenship'],
                                            player_details['damage'],
                                            now_s, player_details['premium']] + [""] * (3 + len(ELIXIRS) * 2)
                        # 3 = buffed at, debuff ends, till change
                    if not buffs_data[nick][BUFFED_AT]:
                        buffs_data[nick][BUFFED_AT] = now_s

                # Calculate the elixir buff durations
                elixir_bonus = sum(val
                                   for eq_type, parameters, sorted_data, eq_link in utils.get_eqs(tree)
                                   for val, p in zip(sorted_data, parameters)
                                   if p == "elixir")

                # Update the times of the elixir buff
                for buff in player_details.get("buffs", []):
                    if "elixir" not in buff:
                        continue
                    size = buff.split("elixir")[1].split("_")[0]
                    elixir = buff.split("elixir")[0]
                    index = ELIXIRS.index(elixir)
                    if nick not in buffs_data:
                        buffs_data[nick] = [profile_link, player_details['citizenship'],
                                            player_details['damage'],
                                            now_s, player_details['premium']] + [""] * (3 + len(ELIXIRS) * 2)
                        # 3 = buffed at, debuff ends, till change
                    if not buffs_data[nick][base_columns + index]:
                        buffs_data[nick][base_columns + index] = str(
                            timedelta(minutes=(1 + elixir_bonus / 100) * BUFF_SIZES[size]))
                        buffs_data[nick][base_columns + index + len(ELIXIRS)] = now_s

                if player["login"] in buffs_data:  # update last seen
                    buffs_data[player["login"]][LAST_SEEN] = now_s

            # Update the buffed and debuffed times
            day_seconds = 24 * 60 * 60  # seconds in a day
            for nick in list(buffs_data):  # Convert to list to avoid 'dictionary changed size during iteration' error
                player = buffs_data[nick]
                days = 2  # if row[PREMIUM] else 3  (non-premium debuff used to last for 3 days)

                # Calculate the seconds since the player was buffed
                if player[BUFFED_AT]:
                    buffed_at = utils.datetime_from_str(player[BUFFED_AT])
                    buffed_seconds = (now - buffed_at).total_seconds()
                    player[DEBUFF_ENDS] = utils.datetime_to_str(timedelta(days=days) + buffed_at)
                else:
                    buffed_seconds = 0

                # Determine time remaining until buff/debuff status changes
                if 0 < buffed_seconds < day_seconds:  # If buffed within the last 24h
                    seconds_until_change = day_seconds - buffed_seconds
                elif day_seconds < buffed_seconds < day_seconds * days:  # If in debuff period
                    debuff_ends = utils.datetime_from_str(player[DEBUFF_ENDS])
                    seconds_until_change = (debuff_ends - now).total_seconds()
                else:  # If no buffs/debuffs are active
                    seconds_until_change = 0

                # Update the time remaining until buff/debuff status changes
                if seconds_until_change > 0:
                    player[TILL_CHANGE] = utils.format_seconds(seconds_until_change)
                else:  # Reset timers if no active buffs or debuffs
                    player[BUFFED_AT] = player[DEBUFF_ENDS] = player[TILL_CHANGE] = ""

                # Update elixir buff timers
                for elixir in range(base_columns, base_columns + len(ELIXIRS)):
                    if not player[elixir]:
                        try:
                            player[elixir + len(ELIXIRS)] = ""
                        except IndexError:
                            print(f"index error for {nick} at {server}")
                        continue
                    elapsed_since_update = now - utils.datetime_from_str(last_update)
                    is_negative = "-" in player[elixir]
                    player[elixir] = player[elixir].replace("-", "")
                    try:
                        elixir_time = datetime.strptime(player[elixir], "%H:%M:%S")
                    except ValueError:
                        player[elixir] = player[elixir + len(ELIXIRS)] = ""
                        continue

                    elixir_duration = timedelta(hours=elixir_time.hour, minutes=elixir_time.minute,
                                                seconds=elixir_time.second)
                    remaining_seconds = (elixir_duration - elapsed_since_update).total_seconds()
                    if not is_negative:  # TODO: is there a nicer way to replace this logic?
                        is_negative = remaining_seconds < 0
                        if is_negative:  # If the timer is negative, calculate the actual remaining time
                            elixir_start = utils.datetime_from_str(player[elixir + len(ELIXIRS)])
                            remaining_seconds += day_seconds - (now - elixir_start).total_seconds()

                    if remaining_seconds > 0:
                        player[elixir] = (("-" if is_negative else "") + utils.format_seconds(remaining_seconds))
                    else:
                        player[elixir] = player[elixir + len(ELIXIRS)] = ""

                # Remove the player if there are no active buffs or elixirs
                if not any(player[i] for i in range(TILL_CHANGE, base_columns + len(ELIXIRS))):
                    del buffs_data[nick]

            # Sort the data for presentation in the spreadsheet, and update the database
            sorted_data = {"Last update:": [now_s, "(game time)."] + [""] * (base_columns - 2 + len(ELIXIRS)),
                           "Nick": ["Link", "Citizenship", "Total Dmg", "Last Seen", "Premium", "Buffed At",
                                    "Debuff Ends", "Till Status Change"] +
                                   [x.title() for x in ELIXIRS] + [f"{x.title()} Buffed At" for x in ELIXIRS]
                           }
            # sort by citizenship then nick
            sorted_data.update(dict(sorted(buffs_data.items(), key=lambda x: (x[1][CITIZENSHIP], nick))))
            buffs_data.clear()  # Clear the data to free up memory
            should_update_sheet = is_first_update or randint(1, 10) == 1
            print(f"Collected {len(sorted_data)} buff data for {server}, updating db" + (" and sheet" if should_update_sheet else ""))
            if should_update_sheet:
                await utils.spreadsheets(
                    servers[server], "buffs", f"A1:Q{len(sorted_data) + 1}",
                    [([v[0], k] + v[1:]) if k != "Last update:" else [k] + v
                     for k, v in sorted_data.items()], delete=True)
                is_first_update = False
            await utils.replace_one("buffs", server, sorted_data)
            sorted_data.clear()
            print("Updated buffs for", server)
        except Exception as e:
            error_traceback = traceback.format_exc()
            print(server, error_traceback if len(error_traceback) < MAX_ERROR_LENGTH else "buffs long error")
        await asyncio.sleep(max(300 - time.time() + loop_start_time, 1))


async def update_time(server: str) -> None:
    print("start update_time", server)
    """Asynchronously updates the online time statistics of players in the e-sim game."""
    # Constants for indexes in the player data array
    NICK, CITIZENSHIP, TOTAL_MINUTES, TOTAL_AVG, MONTH_MINUTES, MONTH_AVG = range(6)

    base_url = f'https://{server}.e-sim.org/'
    initial_date_info = {
        "primera": ["Minutes online (since 10/12/20)", "10/12/2020"],
        "luxia": ["Minutes online (since day 1)", "11/02/2022"],
        "runa": ["Minutes online (since day 1)", "28/08/2026"],
        "nubia": ["Minutes online (since 30/10/26)", "30/10/2026"],
    }
    default_date_info = ["Minutes online (since 19/05/2020)", "19/05/2020"]

    # Define the headers for the data collection
    headers = ["Link", "Nick", "Citizenship",
               initial_date_info.get(server, default_date_info)[0],
               "Avg. per day", "Minutes online (this month)", "Avg. per day"]

    is_first_update = True
    while True:
        loop_start_time = time.time()
        try:
            now = utils.current_datetime()
            player_data = await utils.find_one("time_online", server)  # Retrieve current player time online data
            player_data.pop("_headers", None)  # Remove headers if they are in the data already

            # Update player data from the API content
            for player_info in await utils.get_content(f"{base_url}apiOnlinePlayers.html"):
                player = json.loads(player_info)
                citizen_id = str(player['id'])
                player_stats = player_data.setdefault(
                    citizen_id, [player['login'], utils.get_countries(server, player['citizenship']), 0, "", 0, ""])
                player_stats[TOTAL_MINUTES] += 1
                player_stats[MONTH_MINUTES] += 1
                player_stats[CITIZENSHIP] = utils.get_countries(server, player['citizenship'])
                player_stats[NICK] = player['login']

            # Calculate averages and update data
            minutes_in_day = 24 * 60
            seconds_in_day = minutes_in_day * 60
            date_format = "%d/%m/%Y"
            start_date = datetime.strptime(initial_date_info.get(server, default_date_info)[1], date_format)
            start_of_month = max(start_date,
                                 datetime.strptime(f"01/{now.strftime('%m')}/{now.strftime('%Y')}", date_format))
            days_since_start = (now - start_date).total_seconds() // seconds_in_day + 1
            days_since_month_start = (now - start_of_month).total_seconds() // seconds_in_day + 1

            if player_data:
                days_online_top_player = next(iter(player_data.values()))[MONTH_MINUTES] // minutes_in_day + 1
            else:
                days_online_top_player = 0
            is_new_month = days_online_top_player > days_since_month_start

            # Update averages for each player
            seconds_len = 3
            for player_stats in player_data.values():
                if is_new_month:
                    player_stats[MONTH_MINUTES] = 1
                player_stats[TOTAL_AVG] = str(timedelta(
                    minutes=player_stats[TOTAL_MINUTES] // days_since_start))[:-seconds_len]
                player_stats[MONTH_AVG] = str(timedelta(
                    minutes=player_stats[MONTH_MINUTES] // days_since_month_start))[:-seconds_len]

            # Sort and limit the data
            # (once we reach 3000 players, we will remove the bottom 100 players, this way we allow new players to be added to the list)
            max_saved_players = 3000
            min_saved_players = 2900
            keep = max_saved_players if len(player_data) < max_saved_players else min_saved_players
            player_data = dict(sorted(
                player_data.items(), key=lambda item: (item[1][MONTH_MINUTES], item[1][TOTAL_MINUTES]),
                reverse=True)[:keep])

            # Update the headers with the current time
            current_time = utils.current_datetime_str()
            player_data["_headers"] = headers[1:] + [current_time]

            # Persist the updated data
            await utils.replace_one("time_online", server, player_data)

            # Update the spreadsheet
            if is_first_update or randint(1, 30) == 1:
                del player_data["_headers"]
                await utils.spreadsheets(servers[server], "Time online", f"A1:G{len(player_data) + 1}",
                                         [headers] + [[f"{base_url}profile.html?id={player_id}"] + stats for
                                                      player_id, stats in player_data.items()][:999])
                is_first_update = False

            player_data.clear()
        except Exception:
            error_traceback = traceback.format_exc()
            print(server, error_traceback if len(error_traceback) < MAX_ERROR_LENGTH else "time online long error")

        await asyncio.sleep(max(60 - time.time() + loop_start_time, 1))


async def update_monetary_market(pool: asyncmy.Pool):
    print("start update_monetary_market")
    while True:
        mm_per_server = {server: {} for server in servers}
        loop_start_time = time.time()

        for server in reversed(list(servers)):
            try:
                base_url = f'https://{server}.e-sim.org/'
                # get data
                for country_id in countries_per_server[server]:
                    monetary_market_ration = 0
                    try:
                        url = f'{base_url}monetaryMarketOffers?sellerCurrencyId=0&buyerCurrencyId={country_id}&page=1'
                        tree = await utils.get_content(url)

                        ratios = tree.xpath("//*[@class='ratio']//b/text()")
                        amounts = tree.xpath("//*[@class='amount']//b/text()")

                        for ratio, amount in zip(ratios, amounts):
                            ratio, amount = float(ratio), float(amount)
                            if ratio * amount > 1:  # ignore offers worth less than 1 gold
                                monetary_market_ration = ratio
                                break
                        if not monetary_market_ration and ratios:
                            monetary_market_ration = float(ratios[-1])
                    except Exception as e:
                        print("ERROR update_monetary_market", server, e)
                    mm_per_server[server][str(country_id)] = min(1.4, monetary_market_ration)
                    await asyncio.sleep(0.35)

                # update history
                today = utils.current_datetime_str('%Y-%m-%d')
                for country_id, price in mm_per_server[server].items():
                    query = """
                    INSERT INTO collections.mm_history (server, country_id, date, price, count)
                    VALUES (%s, %s, %s, %s, 1)
                    ON DUPLICATE KEY UPDATE count = count + 1
                    """
                    await db_utils.execute_query(pool, query, (server, country_id, today, price))

                # update db
                now = utils.current_datetime_str()
                mm_per_server[server]["last_update"] = now
                await utils.replace_one("mm", server, mm_per_server[server])
            except Exception:
                error_traceback = traceback.format_exc()
                print(server, error_traceback if len(error_traceback) < MAX_ERROR_LENGTH else "monetary_market long error")

        now = utils.current_datetime_str()
        values = [["Country Name", "Currency"] + list(servers) + [f"Last update: {now} (game time)."]]

        for country_id, country_details in countries_per_id.items():
            name, currency = country_details[0].title(), country_details[-1].upper()
            if any(str(country_id) in mm_per_server[server] for server in servers):
                values.append([name, currency] + [
                    f"=HYPERLINK(\"https://{server}.e-sim.org/monetaryMarket.html?buyerCurrencyId={country_id}\", {mm_per_server[server][str(country_id)]})"
                    if str(country_id) in mm_per_server[server] else "" for server in servers])
        mm_per_server.clear()
        values[1:] = sorted(values[1:])
        if len(values) > 1:
            try:
                await utils.spreadsheets(PRODUCT_SHEET, "Monetary Market", f"A1:K{len(values) + 1}", values, True)
            except Exception:
                error_traceback = traceback.format_exc()
                print(error_traceback if len(error_traceback) < MAX_ERROR_LENGTH else "monetary_market long error")

        values.clear()
        await asyncio.sleep(max(3600 - time.time() + loop_start_time, 1))


async def update_prices(pool: asyncmy.Pool, server: str) -> None:
    print("start update_prices", server)
    """Continuously updates the product prices database from the e-sim game for a given server."""
    base_url = f'https://{server}.e-sim.org/'
    is_first_update = True
    raw_products = ("Iron", "Diamonds", "Grain", "Oil", "Stone", "Wood")
    while True:
        loop_start_time = time.time()
        try:
            offers = defaultdict(list)
            total_stock_per_product = defaultdict(int)
            db_mm = await utils.find_one("mm", server)
            for index, offer in enumerate(await utils.get_content(f"{base_url}apiProductMarket.html?id=-1")):
                country_id = offer["countryId"]
                product_type = offer["resource"].title()
                product_key = f"Q{offer['quality']} {product_type}" if product_type not in raw_products else product_type
                price = db_mm.get(str(country_id), 0) * float(offer["price"])
                if price * offer["quantity"] < 1:  # ignore offers worth less than 1 gold
                    continue
                total_stock_per_product[product_key] += offer["quantity"]

                # keep only the 5 cheapest offers
                offer = {"country_id": country_id, "price": round(price, 4), "stock": offer["quantity"]}
                price = -offer["price"]
                heap = offers[product_key]
                if len(heap) < 5:
                    heapq.heappush(heap, (price, index, offer))
                elif price > heap[0][0]:
                    heapq.heapreplace(heap, (price, index, offer))
                # else ignore the offer

            db_mm.clear()

            # sort offers by price
            for product_key, product_offers in offers.items():
                offers[product_key] = sorted([x[-1] for x in product_offers], key=lambda x: x["price"])

            # Update the history
            now = utils.current_datetime()
            if server not in temp_servers:
                this_month = now.strftime("%Y-%m") + "-01"
            else:
                this_month = now.strftime("%Y-%m-%d")
            now_s = utils.current_datetime_str()

            results = defaultdict(list)
            for product_key, product_offers in offers.items():
                quality, product_type = product_key[1:].split() if product_key[0] == "Q" else (1, product_key)
                n = 0
                price = 0
                for offer in product_offers:
                    country_id = offer["country_id"]
                    link = f"{base_url}productMarket.html?resource={product_type.upper()}&countryId={country_id}&quality={quality}"
                    monetary_market_link = f"{base_url}monetaryMarket.html?buyerCurrencyId={country_id}"
                    results[product_key].append(
                        [offer["price"], offer["stock"], utils.get_countries(server, country_id), link,
                         monetary_market_link])

                    # Calculate the average price of the top 1% of total offers
                    # (+1 to avoid division by 0 for <100 offers)
                    stock_left = int(total_stock_per_product[product_key] * 0.01 - n) + 1
                    if stock_left > 0:
                        stock = min(stock_left, offer["stock"])  # stock left to reach 1% of total stock
                        price += stock * offer["price"]
                        n += stock

                # Update history
                avg_price = round(price / n if n else 0, 4)
                query = """
                    INSERT INTO collections.prices_history (server, product, date, price, count)
                    VALUES (%s, %s, %s, %s, 1)
                    ON DUPLICATE KEY UPDATE count = count + 1
                """
                await db_utils.execute_query(pool, query, (server, product_key, this_month, avg_price))

            offers.clear()
            total_stock_per_product.clear()

            # Update the spreadsheet with processed data
            new_values = []
            headers = {"Product": [
                ["Price", "Stock", "Country", "Link", "Monetary market", f"Last update: {now_s} (game time)."]]}
            headers.update(dict(sorted(results.items())))
            results = headers
            if len(results) > 1:
                await utils.replace_one("price", server, results)

                # format results
                for product, offers in results.items():
                    for index, offer in enumerate(offers[:5]):
                        row = ([product] if index == 0 else [""]) + offer
                        new_values.append(row)
                    if len(new_values) > 1:
                        new_values.append(["", "-", "-", "-"])

                if is_first_update or randint(1, 3) == 1:
                    await utils.spreadsheets(PRODUCT_SHEET, server, f"A1:G{len(new_values) + 1}", new_values, True)
                    is_first_update = False
            results.clear()
            new_values.clear()
        except Exception:
            error_traceback = traceback.format_exc()
            print(server, error_traceback if len(error_traceback) < MAX_ERROR_LENGTH else "price long error")

        await asyncio.sleep(max(1000 - time.time() + loop_start_time, 1))


async def delay(coro, index: int, seconds: int):
    if index > 0:
        await asyncio.sleep(seconds)
    await coro


def start_tasks(pool: asyncmy.Pool) -> list[asyncio.Task]:
    """Start all update tasks on the running loop and return them.

    The caller must keep the returned list: asyncio only holds weak references to tasks.
    """
    tasks = [asyncio.create_task(update_monetary_market(pool))]
    for i, server in enumerate(servers):
        tasks.append(asyncio.create_task(delay(update_buffs(server), i, 30 + i * 120 // len(servers))))
        tasks.append(asyncio.create_task(delay(update_prices(pool, server), i, 10 + i * 900 // len(servers))))
        tasks.append(asyncio.create_task(delay(update_time(server), i, 20 + i * 120 // len(servers))))
    return tasks


async def stop_tasks(tasks: list[asyncio.Task]) -> None:
    for task in tasks:
        task.cancel()
    await asyncio.gather(*tasks, return_exceptions=True)
    await utils.close_sessions()


async def main():
    """Standalone mode: python3.12 -m update_db.bot (normally it runs inside main.py)."""
    pool = await utils.create_pool()
    tasks = start_tasks(pool)
    try:
        await asyncio.Future()  # run forever
    finally:
        await stop_tasks(tasks)
        pool.close()
        await pool.wait_closed()


if __name__ == "__main__":
    try:
        asyncio.run(main())
    except KeyboardInterrupt:
        print("Shutting down...")
