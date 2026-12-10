import csv
import io
from datetime import UTC, datetime, time, timedelta
from zoneinfo import ZoneInfo

import aiomysql
import discord
from aiomysql.cursors import DictCursor

from data_access.db_manager import db_manager
from records import QueueEntry

DENVER_TZ = ZoneInfo("America/Denver")


async def add_queue_history_item(queue_entry: QueueEntry, student_user: discord.User, ta: str) -> int:
    """Adds information about the student's help queue entry to the database and returns its associated key to be used for later indexing.
    
    Returns: 
        int => id of queue history item
    """
    dequeue_time = datetime.now(UTC)
    async with db_manager.get_conn() as conn:
        conn: aiomysql.Connection
        async with conn.cursor() as cursor:
            cursor: aiomysql.Cursor
            await cursor.execute(
                """INSERT INTO queue_history (
                    student_name,
                    student_discord_id,
                    ta_name,
                    phase,
                    question,
                    enqueue_time,
                    dequeue_time,
                    is_passoff,
                    in_person
                )
                VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s)
                """, (queue_entry.student_name,
                    student_user.id,
                    ta, 
                    queue_entry.phase,
                    queue_entry.details,
                    queue_entry.timestamp, 
                    dequeue_time, 
                    queue_entry.is_passoff, 
                    queue_entry.in_person
                    )
            )
            generated_id = cursor.lastrowid

            return generated_id

async def set_time_finished(id: int):
    now = datetime.now(UTC)
    async with db_manager.get_conn() as conn:
        conn: aiomysql.Connection
        async with conn.cursor() as cursor:
            cursor: aiomysql.Cursor
            await cursor.execute(
                """
                UPDATE queue_history SET time_finished = %s WHERE id = %s
                """, (now, id)
            )

async def get_queue_history_as_csv() -> discord.File:
    # build header from column names
    async with db_manager.get_conn() as conn:
        conn: aiomysql.Connection
        async with conn.cursor(DictCursor) as cursor:
            cursor: DictCursor
            await cursor.execute("""
                SELECT COLUMN_NAME
                FROM INFORMATION_SCHEMA.COLUMNS
                WHERE TABLE_SCHEMA = DATABASE()
                AND TABLE_NAME = 'queue_history'
                ORDER BY ORDINAL_POSITION;
                """
            )
            header = [row["COLUMN_NAME"] for row in await cursor.fetchall()]
            header.append("time_in_queue")
            header.append("time_helped")

            #build rows
            data = []
            await cursor.execute("SELECT * FROM queue_history")
            for row in await cursor.fetchall():
                items:list = []
                items.append(row["id"])
                items.append(row["student_name"])
                items.append(row["student_discord_id"])
                items.append(row["TA_name"])
                items.append(row["phase"])
                items.append(row["question"])

                items.append(_to_denver_time(row["enqueue_time"]))
                items.append(_to_denver_time(row["dequeue_time"]))

                items.append(row["is_passoff"])
                items.append(row["in_person"])
                items.append(_to_denver_time(row["time_finished"]))
                
                # calculate time in queue
                enqueue_time = _as_utc(row["enqueue_time"])
                dequeue_time = _as_utc(row["dequeue_time"])
                items.append(dequeue_time-enqueue_time)
                #calculate time helped
                try: 
                    time_finished = _as_utc(row["time_finished"])
                    items.append(time_finished - dequeue_time)
                except TypeError:
                    items.append("None")
                data.append(items)

    buffer = io.StringIO()        
    writer = csv.writer(buffer)
    writer.writerow(header)
    writer.writerows(data)

    file = discord.File(io.BytesIO(buffer.getvalue().encode("utf-8")), filename="queue_history.csv")
    return file


async def get_queue_history() -> list:
    async with db_manager.get_conn() as conn:
        conn: aiomysql.Connection
        async with conn.cursor(DictCursor) as cursor:
            cursor: DictCursor
            await cursor.execute("SELECT * FROM queue_history")
            return [row for row in await cursor.fetchall()]


async def get_students_not_finished() -> list[dict]:
    """Gets all students without a time_finished in their queue history
    Returns:
        A list of dictionaries with keys 'student_name', 'TA_name', 'question', and 'phase'"""
    async with db_manager.get_conn() as conn:
        conn: aiomysql.Connection
        async with conn.cursor(DictCursor) as cursor:
            cursor: DictCursor
            await cursor.execute("SELECT student_name, TA_name, question, phase FROM queue_history WHERE time_finished IS NULL")
            return [row for row in await cursor.fetchall()]

async def set_all_as_finished() -> None:
    """ Sets all students not yet finished helped as having finished receiving help at the time of the funciton invocation.
        Used on shutdown.
    """
    async with db_manager.get_conn() as conn:
        conn: aiomysql.Connection
        async with conn.cursor() as cursor:
            cursor: aiomysql.Cursor
            await cursor.execute("UPDATE queue_history SET time_finished = %s WHERE time_finished IS NULL", (datetime.now(UTC),))
    
async def get_times_helped_today(user_id: int) -> int:
    today = datetime.now(DENVER_TZ).date()
    start_local = datetime.combine(today, time.min, tzinfo=DENVER_TZ)
    end_local = datetime.combine(today + timedelta(days=1), time.min, tzinfo=DENVER_TZ)

    # queue_history DATETIME values are stored as UTC without timezone metadata.
    start_utc = start_local.astimezone(UTC).replace(tzinfo=None)
    end_utc = end_local.astimezone(UTC).replace(tzinfo=None)

    async with db_manager.get_conn() as conn:
        conn: aiomysql.Connection
        async with conn.cursor(DictCursor) as cursor:
            cursor: DictCursor
            await cursor.execute(
                """SELECT COUNT(*) AS helped_count
                FROM queue_history
                WHERE student_discord_id = %s
                    AND time_finished >= %s
                    AND time_finished < %s
                    AND is_passoff = 0""",
                (user_id, start_utc, end_utc),
            )
            row = await cursor.fetchone()
            return int(row["helped_count"]) if row else 0

def _as_utc(time: datetime | None) -> datetime | None:
    if time is None:
        return None
    if time.tzinfo is None:
        return time.replace(tzinfo=UTC)
    return time.astimezone(UTC)


def _to_denver_time(time: datetime | None) -> datetime | None:
    if time is None:
        return None
    return _as_utc(time).astimezone(DENVER_TZ)
