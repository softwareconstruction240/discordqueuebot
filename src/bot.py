import asyncio
import os
import random
from datetime import UTC, datetime

import aiomysql
import discord
from discord import app_commands
from discord.utils import get
from dotenv import load_dotenv

from data_access.config_dao import auto_queue_scheduler
from data_access.db_manager import db_manager
from data_access.queue_history_dao import (
    get_students_not_finished,
    set_all_as_finished,
    set_time_finished,
)
from data_access.server_info_dao import get_id
from help_queue import HelpQueue
from records import QueueEntry, format_phase
from server_script import setup_server, takedown
from ui.helpers.constants import Channels, Roles
from ui.helpers.discord_helpers import count_total_tas_in_voice, update_queue_messages
from ui.views.queue_view import QueueView
from ui.views.ta_view import TAView

load_dotenv("./resources/.env")

intents = discord.Intents.default()
intents.message_content = True

class Bot(discord.Client):
    """
    The core bot client that manages the help queue, UI views, and scheduled tasks.
    Extends discord.Client to handle queue interactions and audio notifications.
    """
    def __init__(self):
        super().__init__(intents=intents)
        self.tree = app_commands.CommandTree(self)
        self.queue: HelpQueue = HelpQueue()
        self.queue_status_message_id: int | None = None
        self.help_queue_count_message_id: int | None = None
        self._player_task: asyncio.Task | None = None
        self.help_map: map[str, list[tuple[int, int]]] = {}

    async def setup_hook(self):
        """
        Initializes bot UI components (views) and starts background scheduling tasks 
        before the bot fully connects to Discord.
        """
        await db_manager.connect()
        self.add_view(QueueView())
        self.add_view(TAView())
        auto_queue_scheduler.start(self) 
        asyncio.create_task(self._refresh_queue_status_messages())    
        asyncio.create_task(self._refresh_help_map()) 
        await self.tree.sync()

    async def on_ready(self):
        for guild in self.guilds:
            await update_queue_messages(self, guild)
        # ensure player task isn't left running accidentally
        if self._player_task is None and getattr(self.queue, 'entries', None) and len(self.queue.entries) > 0:
            # start player only if queue not empty and not started yet
            self._player_task = asyncio.create_task(self._play_notifications())

    async def close(self):
        self.queue.is_open = False
        await set_all_as_finished()
        for guild in self.guilds:
            await update_queue_messages(self, guild)
        await db_manager.close()
        await super().close()

    async def _get_ta_voice_channel(self, guild: discord.Guild) -> discord.VoiceChannel | None:
        channel_id = await get_id(Channels.TA_VOICE_CHANNEL_NAME, guild.id)
        return get(guild.voice_channels, id=channel_id)
            

    async def _play_notifications(self, guild: discord.Guild) -> None:
        """Join TA voice channel and play random mp3 from resources once per minute until queue empty."""
        resources_dir = os.path.join(os.path.dirname(__file__), "resources")

        while True:
            async with self.queue.lock:
                empty = len(self.queue.entries) == 0
            if empty:
                break

            channel = await self._get_ta_voice_channel(guild)
            if channel is None:
                await asyncio.sleep(60)
                continue

            try:
                # connect if not connected
                vc = channel.guild.voice_client
                if vc is None:
                    vc = await channel.connect()

                # choose random mp3
                chosen = None
                if resources_dir and os.path.isdir(resources_dir):
                    files = [f for f in os.listdir(resources_dir) if f.lower().endswith('.mp3')]
                    if files:
                        chosen = os.path.join(resources_dir, random.choice(files))

                if chosen:
                    if vc.is_playing():
                        vc.stop()
                    source = discord.FFmpegPCMAudio(chosen)
                    vc.play(source)
                    # wait until finished or 60s
                    waited = 0
                    while vc.is_playing() and waited < 120:
                        await asyncio.sleep(1)
                        waited += 1

                # wait one minute between plays
                await asyncio.sleep(60)
            except (TimeoutError, discord.DiscordException, OSError) as e:
                print(f"Notification playback error: {e}")
                await asyncio.sleep(60)

        # queue empty, disconnect
        try:
            for joined_guild in self.guilds:
                if joined_guild.voice_client:
                    await joined_guild.voice_client.disconnect()
        except (discord.DiscordException, AttributeError) as e:
            print(f"Voice disconnect error: {e}")

        self._player_task = None

    async def _get_ta_channel(self, guild: discord.Guild) -> discord.TextChannel | None:
        channel_id = await get_id(Channels.TA_TEXT_CHANNEL_NAME, guild.id)
        return get(guild.text_channels, id=channel_id)
        
    async def _get_help_channel(self, guild: discord.Guild) -> discord.TextChannel | None:
        channel_id = await get_id(Channels.HELP_CHANNEL_NAME, guild.id)
        return get(guild.text_channels, id=channel_id)
    
    async def _get_wait_time(self, guild: discord.Guild):
        if not self.queue.is_open:
            return ""

        # compute expected wait time using recent queue history, available tas, and queue size
        num_tas = await count_total_tas_in_voice(guild=guild)

        from service.queue_history_service import (
            NoTasOnlineError,
            calculate_expected_wait_time,
        )
        async with self.queue.lock:
            queue_size = len(self.queue.entries)
        available_tas = num_tas - len(self.help_map.keys())
        
        #calculate wait time as if you were to join the queue right now
        try:
            time = await calculate_expected_wait_time(num_tas, queue_size, available_tas, position=queue_size+1)
            minutes = int(time // 60)
            seconds = time % 60
            return f" — expected wait: {minutes}m {seconds}s"
        except NoTasOnlineError:
            return " — No TAs Online"
    
    async def _build_student_status_message(self, guild: discord.Guild) -> str:
        status = "OPEN" if self.queue.is_open else "CLOSED"
        async with self.queue.lock:
            count = len(self.queue.entries)
        wait_text = await self._get_wait_time(guild)
        return f"**Help Queue Status: {status} — {count} student{'s' if count != 1 else ''} in queue{wait_text}**"


    async def _build_ta_status_message(self, guild: discord.Guild) -> str:
        status = "OPEN" if self.queue.is_open else "CLOSED"
        queue_text = await self.queue.view()
        wait_text = await self._get_wait_time(guild)
        students_being_helped: str = await self._get_active_students()
        currently_helped = f"\n\n**Currently Being Helped:**\n{students_being_helped}" if students_being_helped else ""

        return f"**Help Queue Status: {status}{wait_text}**\n{queue_text}{currently_helped}"

    async def _get_ta_status_message(self, guild: discord.Guild) -> discord.Message | None:
        ta_channel = await self._get_ta_channel(guild)
        if ta_channel is None:
            return None

        if self.queue_status_message_id is not None:
            try:
                return await ta_channel.fetch_message(self.queue_status_message_id)
            except discord.NotFound:
                self.queue_status_message_id = None

        async for message in ta_channel.history(limit=50):
            message: discord.Message
            if message.author == self.user and message.content.startswith("**Help Queue Status:"):
                self.queue_status_message_id = message.id
                return message

        status_message = await ta_channel.send(await self._build_ta_status_message(guild))
        self.queue_status_message_id = status_message.id
        return status_message

    async def _get_student_status_message(self, guild: discord.Guild) -> discord.Message | None:
        help_channel = await self._get_help_channel(guild)
        if help_channel is None:
            return None

        if self.help_queue_count_message_id is not None:
            try:
                return await help_channel.fetch_message(self.help_queue_count_message_id)
            except discord.NotFound:
                self.help_queue_count_message_id = None

        async for message in help_channel.history(limit=50):
            if message.author == self.user and message.content.startswith("**Help Queue Status:"):
                self.help_queue_count_message_id = message.id
                return message

        count_message = await help_channel.send(await self._build_student_status_message(guild))
        self.help_queue_count_message_id = count_message.id
        return count_message

    async def update_ta_status_message(self, guild: discord.Guild) -> None:
        ta_status_message = await self._get_ta_status_message(guild)
        if ta_status_message is None:
            return

        await ta_status_message.edit(content=await self._build_ta_status_message(guild))

    async def update_student_status_message(self, guild: discord.Guild) -> None:
        student_status_message = await self._get_student_status_message(guild)
        if student_status_message is None:
            return

        await student_status_message.edit(content=await self._build_student_status_message(guild))

    async def _get_active_students(self) -> str | None:
        students: list[dict] = await get_students_not_finished()
        if len(students) == 0:
            return None
        str_builder = ""
        for student in students:
            phase_str = format_phase(student.get("phase", "?"))
            question_str = f" - {student['question']}" if student.get('question') else ""
            str_builder += f"- {student['TA_name']} is helping {student['student_name']} ({phase_str}{question_str})\n"
        return str_builder

    async def _refresh_queue_status_messages(self) -> None:
        while not self.is_closed():
            try:
                await asyncio.sleep(60)
                for guild in self.guilds:
                    await update_queue_messages(self, guild)
            except asyncio.CancelledError:
                break
            except (discord.DiscordException, aiomysql.Error) as e:
                print(f"Queue refresh task error: {e}")

    async def _refresh_help_map(self) -> None:
        """Removes any TAs not currently online from the help_map to avoid problems with TAs forgetting to click "finish helping student"."""
        while True:
            try:
                await asyncio.sleep(60*20)
                
                # get all online TAs
                online_ta_names = []
                for guild in self.guilds:
                    ta_role_id = await get_id(Roles.TA_ROLE, guild.id)
                    ta_role = get(guild.roles, id=ta_role_id)
                    for voice_channel in guild.voice_channels:
                        online_ta_names.extend([member.name for member in voice_channel.members if ta_role in getattr(member, "roles", [])])

                # add offline TAs to the list of TAs to process
                offline_tas = []
                for name in self.help_map:
                    if name not in online_ta_names:
                        offline_tas.append(name)
                
                # remove all students from the help_map that were being helped by the offline TAs and update the db table
                for ta in offline_tas:
                    student_list: list = self.help_map.pop(ta)
                    for _ in range(len(student_list)):
                        tableid, _ = student_list.pop()
                        await set_time_finished(tableid)
            except asyncio.CancelledError:
                break
            except aiomysql.Error as e:
                print(f"Refresh Help map task error: {e}")



    async def queue_handler(self, interaction: discord.Interaction, question, is_passoff, in_person, student_name: str, phase: str = "?"):
        """
        Processes a new request to join the help queue, creates a QueueEntry, 
        updates the UI, and triggers the audio notification system if needed.

        Args:
            interaction (discord.Interaction): The user interaction context.
            question (str): The student's question or issue details.
            is_passoff (bool): Indicates if this is a required pass-off assignment.
            in_person (bool): Indicates if the student is physically present.
            student_name (str): The student's actual name.
            phase (str): Single character phase identifier.
        """
        entry = QueueEntry(
            user_id=interaction.user.id,
            username=interaction.user.display_name,
            student_name=student_name,
            details=question,
            is_passoff=is_passoff,
            timestamp=datetime.now(UTC),
            in_person=in_person,
            phase=phase
        )

        await self.queue.add(entry)
        await update_queue_messages(self, interaction.guild)
        # start playing notifications while queue has entries
        async with self.queue.lock:
            had = len(self.queue.entries) > 0
        if had and (self._player_task is None or self._player_task.done()):
            self._player_task = asyncio.create_task(self._play_notifications(interaction.guild))


bot = Bot()

@bot.tree.command(name="queue")
async def queue_panel(interaction: discord.Interaction):
    await interaction.response.defer(thinking=True)
    await interaction.followup.send(
        view=QueueView()
    )

@bot.tree.command(name="ta")
async def ta_panel(interaction: discord.Interaction):
    await interaction.response.defer(thinking=True)
    await interaction.followup.send(
        view=TAView()
    )

@bot.tree.command(name="setup")
async def setup(interaction: discord.Interaction):
    await interaction.response.defer(thinking=True, ephemeral=True)
    try:
        await setup_server(interaction)
        await interaction.followup.send("Setup complete! Bot is ready to go!")
    except PermissionError as e:
        await interaction.followup.send(str(e))
    except (discord.DiscordException, aiomysql.Error):
        await interaction.followup.send("Some kind of unknown error occured!")
        raise

@bot.tree.command(name="reset")
async def reset(interaction: discord.Interaction):
    await interaction.response.defer(thinking=True, ephemeral=True)
    try: 
        await takedown(interaction)
        await interaction.followup.send("Reset Complete!")
    except discord.NotFound as e:
        print(e.with_traceback(None))
    except PermissionError as e:
        await interaction.followup.send(str(e))

    

token: str = os.getenv("TOKEN")
bot.run(token)
