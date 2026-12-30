""" This program is intended to be able to moderate and automate an entire
run through, from GAN training to SCFT step 2.\n
Example usage: python auto_run.py log.txt param.json param_custom.json"""

import subprocess
import sys
from enum import Enum
import json
from pathlib import Path
import shutil
import time

from datetime import timedelta
from datetime import datetime
import re

import logging
logger = logging.getLogger(__name__)

def init_template(text: str, replace: dict) -> str:
    """Replaces all key-value pairs in a provided string.

    Args:
        text: The text to modify.
        replace: A dict containing keys to be replaced and values to replace 
            each key with.

    Returns:
        A copy of `text` with all instances of `replace`'s keys replaced with 
        their respective values.

    Note:
        If a later key is present in an earlier value, it could potentially be 
        overwritten!
    """
    for key, value in replace.items():
        text = text.replace(key, value)

    return text

def init_template_file(in_path: str, out_path: str, replace: dict):
    """Automatically handles file input/output with `init_template()`.

    Args:
        in_path: The file to read from. The files contents acts as
            `init_template()`'s `text` parameter.
        out_path: The file to write the replaced text to.
        replace: A dict containing keys to be replaced and values to replace
            each key with.

    See Also:
        init_template: Replace all key-value pairs in a provided string.
    """
    logger.info(f"Attempting to replace template at {in_path}...")

    with open(in_path, "r") as f:
        text = f.read()

    repl = init_template(text, replace)

    with open(out_path, "w") as f:
        f.write(repl)

    logger.info(f"Wrote file to {out_path}!")

def str_to_timedelta(time: str) -> timedelta:
    """Converts time strings formatted "HH:MM:SS" to datetime.timedelta objects.

    Args:
        time: A time string formatted like "HH:MM:SS."
        
    Returns:
        A timedelta object containing the time represented by `time`.
        
    See Also:
        timedelta_to_str: Converts datetime.timedelta objects to time strings 
            formatted "HH:MM:SS".
    """
    h, m, s = time.split(":")
    delta = timedelta(hours = int(h), minutes = int(m), seconds = int(s))

    return delta

def timedelta_to_str(delta: timedelta):
    """Converts datetime.timedelta objects to time strings formatted "HH:MM:SS".

    Args:
        delta: A datetime timedelta object.
        
    Returns:
        A string containing the time held in `delta`, formatted like "HH:MM:SS".
        
    See Also:
        str_to_timedelta: Converts time strings formatted "HH:MM:SS" to
            datetime.timedelta objects.
    """
    h = int(delta.total_seconds() // 3600)
    m = int((delta.total_seconds() % 3600) // 60)
    s = int(delta.total_seconds() % 60)

    return f"{h:02d}:{m:02d}:{s:02d}"

def add_time_strings(time_1: str, time_2: str):
    """Adds two time strings formatted "HH:MM:SS" together.
    
    Converts two time strings to datetime.timedelta objects using 
    str_to_timedelta() and adds them. The sum is then converted back into a 
    string using timedelta_to_str(), and is returned. Each string must be formatted like "HH:MM:SS".

    Args:
        time_1: The first time string to add, formatted like "HH:MM:SS".
        time_2: The second time string to add, formatted like "HH:MM:SS".

    Returns:
        The sum of `time_1` and `time_2`, as a string formatted like "HH:MM:SS".
    """
    delt1 = str_to_timedelta(time_1)
    delt2 = str_to_timedelta(time_2)

    total = delt1 + delt2

    return timedelta_to_str(total)

def active_jobs(user: str) -> int:
    """Determines how many Slurm jobs are "active" for a user.
    
    This is found by checking the number of Slurm jobs that are currently 
    PENDING or RUNNING for the specified user with the command\n
        squeue -u `user` -h -r
    This is used by `Job` and `BranchedJob` to ensure the Slurm active job limit is not exceeded.

    Args:
        user: A computer user. This must be a user that exists on the system 
            this program is being executed on.

    Returns:
        The number of active jobs scheduled by `user`.
    """
    logger.info("Attempting to count the number of active jobs...")
    command = ["squeue", "-u", user, "-h", "-r"]

    result = subprocess.run(command, capture_output = True, text = True, check = True)

    jobs = len(result.stdout.strip().splitlines())
    logger.info(f"Found number of active jobs: {jobs}")

    return jobs

def array_vals(array: str) -> int:
    """Returns the amount of values present in a Slurm array.
    
    Slurm arrays may use commas to separate values and hyphens to
    indicate an (inclusive) range.
    
    Args:
        array: The Slurm array to check. Must contain exclusively the 
            characters "0-9", "-", and ",".

    Returns:
        The number of values determined to be present in the Slurm array.

    Examples:
        >>> array_vals("0,3-5,7,9-13")
        10
        >>> array_vals("1-5000")
        5000
    """
    vals = 0

    for v in array.split(","):
        if v.find("-") != -1:
            # for ranges

            # subtract and add one to account for inclusivity
            min, max = v.split("-")

            vals += int(max) - int(min) + 1

        else:
            # pure value
            vals += 1

    return vals


class Job:
    """Represents a Slurm job.

    The general lifecycle of a `Job` is the following:
    1. Initialization (`__init__()`)
    2. Script creation (`create_script()`)
    3. Scheduling (`schedule()`)
    4. Waiting for the job to end (`wait_for_slurm_end()`)
    5. Rescheduling, if `auto_reschedule` is True

    Attributes:
        job_id: The ID of this job. Defaults to "UNSCHEDULED" when `schedule()`
            has not yet been called.\n
            NOTE: While Slurm job IDs are numerical values, this attribute 
            is a string to allow for more simple string formatting and the 
            default value of "UNSCHEDULED".
        status: The most recent Slurm status of this job, such as PENDING, 
            RUNNING, TIMEOUT, FAILED, NODE_FAIL, and OUT_OF_MEMORY. Defaults to 
            "UNSCHEDULED" when `check()` has not yet been called.
        template_path: An absolute path to the Slurm template script to 
            initialize when running `create_script()`, containing various 
            "template parameters". See `read_template()` for a description of 
            what template parameters are.
        param: The parameters to use to fill in the template. See `README.md` 
            and `running/auto_running/param.json` for more detailed information.
        slurm_path: The path to the Slurm script to run when `schedule()` is 
            called. The initialized template script from `template_path` will 
            be written here when `create_script()` is called.
        timeouts: Records how many times this job has timed out. Defaults to 0.
        auto_reschedule: Whether this job should automatically reschedule 
            itself with more time when entering the "TIMEOUT" Slurm status. If 
            false, the program will end execution if a TIMEOUT occurs.
        reschedule_add: How much time to add when rescheduling a job with the 
            TIMEOUT status, if `auto_reschedule` is True. This should be a 
            string formatted like "HH:MM:SS". This time will likely vary 
            between jobs, but a general rule of thumb for this value is 1/4 of 
            the original time.
        limit_conscious: Whether this Job should be "concious" about Slurm's 
            active jobs limit. If True, this Job will periodically call 
            `active_jobs()` when `schedule()` is called, blocking the program 
            until the job limit will not be surpassed. It is highly recommended 
            to set this to True, as it can prevent potential crashes due to 
            having too many active jobs. Only run the program without the 
            setting enabled when you are sure that there will not be enough 
            jobs to hit the limit.

    Note:
        This class likely has issues with detecting the status of array jobs! 
        See `BranchedJob` for a class that better handles arrays (and complex 
        arrays).

    See Also:
        BranchedJob: Represents a group of "branched" Slurm jobs.
    """
    job_id: str
    status: str
    template_path: str
    param: dict
    slurm_path: str
    timeouts: int
    auto_reschedule: bool
    reschedule_add: str
    limit_conscious: bool

    def __init__(self, template_path: str, param: dict,
                 slurm_path: str, auto_reschedule: bool,
                 limit_conscious: bool):
        """Initializes a `Job` object.

        Refer to the class' Attributes description for specific argument 
        descriptions; each argument matches to an attribute. `job_id`, 
        `status`, and `timeouts` do not accept arguments and are initialized to 
        their default values. `reschedule_add` does not accept arguments, and 
        is initialized with the "time_inc" parameter of `param`.
        """
        self.job_id = "UNSCHEDULED"
        self.status = "UNSCHEDULED"
        self.template_path = template_path
        self.param = param
        self.slurm_path = slurm_path
        self.timeouts = 0
        self.auto_reschedule = auto_reschedule
        self.reschedule_add = param['time_inc']
        self.limit_conscious = limit_conscious

    def print_attrs(self, param = False):
        """Logs all of this `Job` object's instance variables.
        
        This method is intended to be used for debugging purposes only.
        
        Args:
            param: Whether to print the param dict. This will likely be a very 
            largely block of text, and should only be enabled if examining 
            specific parameters is necessary.
        """
        logger.info(f"Job ID: {self.job_id} | Status: {self.status}")
        logger.info(f"Template Path: {self.template_path}")
        logger.info(f"Slurm Path: {self.slurm_path}")
        logger.info(f"Timeouts: {self.timeouts}")
        logger.info(f"Auto Resschedule: {self.auto_reschedule}")
        logger.info(f"Reschedule Add: {self.reschedule_add}")
        logger.info(f"Limit Conscious: {self.limit_conscious}")
        if param:
            logger.info(f"Param: {self.param}")

    def read_template(self) -> list:
        """Reads all template parameters from this `Job`'s `template_path`.

        Template parameters are special parameters that may vary from `Job` to 
        `Job`, and are set using values from the `param` dict. They must be 
        enclosed in curly braces ("{}"), and are conventionally named in 
        SCREAMING_SNAKE_CASE. In the event that actualy curly braces are 
        necessary for the script (such as referring to variables in certain 
        contexts in Bash), include at least one backslash ("\\") within the 
        curly braces. The backslashes will be automatically intercepted and 
        removed by `create_script()`.

        Returns:
            A list of all template parameters, inclusive of their enclosing 
            curly braces ("{}").

        See Also:
            create_script: Constructs this `Job`'s Slurm script.
        """
        logger.info(f"Attempting to read template parameters at {self.template_path}...")
        regex = r"(\{.*?\})"

        with open(self.template_path, 'r') as f:
            text = f.read()

        params = list(set(re.findall(regex, text)))

        logger.info("Done!")

        return params

    def create_script(self):
        """Constructs this `Job`'s Slurm script.
        
        First, `read_template()` is called to procure a list of template 
        parameters from `template_path`. Then, the method iterates through each 
        parameter. As noted in `read_template()`, any parameters containing 
        backslashes are automatically skipped, and their backslashes are 
        removed. Otherwise, the method attempts to match a valid parameter in 
        `param`. The conversion from template parameters to dict parameters is 
        to remove the curly braces and make the text all lowercase.
            Example: {MY_EXAMPLE_PARAMETER} -> "my_example_parameter"
        This method requires that all template parameters present at 
        `template_path` have a valid dict parameter in `param` to match to. 
        Finally, the method writes the finalized script that contains the 
        "filled in" parameters to this `Job`'s `slurm_path`. 
        
        See Also:
            read_template: Reads all template parameters from this `Job`'s 
                `template_path`.
        """
        logger.info("Attempting to write template...")

        params = self.read_template()

        replacements = {}

        logger.info("Attempting to locate parameters...")

        for p in params:
            if "\\" in p:
                replacements[p] = p.replace("\\", "")
                continue

            # convert template parameters (styled like {MY_PARAM}) to
            # lowercase dict keys (styled like my_param)
            p_target = p.strip("{}").lower()
            # set each template parameter to its corresponding dict parameter
            replacements[p] = self.param[p_target]

        logger.info("Done!")

        init_template_file(self.template_path, self.slurm_path, replacements)

    def limit_check(self):
        """Blocks until the Slurm active job limit will not be surpassed by 
        scheduling this job.
        
        This method waits 120 seconds between Slurm calls to avoid bogging down 
        the Slurm API. There is currently no argument to modify this, but 120s 
        should be a reasonable period for almost all use cases. If the key 
        "array" is present in `param`, this method will wait until the whole 
        array does not surpass the limit. Otherwise, it is assumed (and should 
        be the case) that calling `schedule()` only schedules one Slurm job. 
        This means that, if present, the key "array" MUST obey the contract 
        outlined by `array_vals()`. This method is automatically called by 
        `schedule()` if `limit_conscious` is True.

        See Also:
            array_vals: Returns the amount of values present in a Slurm array.
            schedule: Schedules this Slurm job to run.
        """
        if "array" in self.param:
            count = array_vals(self.param["array"])
        else:
            count = 1

        num = active_jobs(self.param["user"])

        logger.info(f"Active jobs: {num} | Job(s) to add: {count}")

        if num + count < self.param["job_limit"]:
            logger.info(f"Count ({num + count}) does not exceed {self.param['job_limit']}! Continuing...")
            return
        else:
            logger.info(f"Count ({num + count}) exceeds {self.param['job_limit']}! Waiting...")
            time.sleep(120)
            self.limit_check()

    def schedule(self):
        """Schedules this Slurm job to run.
        
        This method will likely not work if `create_script()` has not yet been
        called. If `limit_conscious` is True, this method calls `limit_check()` 
        before scheduling the job to ensure that the Slurm active job limit is 
        not exceeded (see Note). Otherwise, the method will instantly attempt 
        to schedule the job. To schedule the job, the following command is run 
        using this `Job`'s `slurm_path`\n
            sbatch --parsable `slurm_path`
        
        Returns:
            The Slurm job ID of the scheduled job.

        Note:
            While it has not been observed, it may be possible for two 
            `Job`s or `BranchedJob`s to call `limit_check()` at a near enough 
            time to each other that both jobs determine it to be safe to 
            schedule themselves, yet one ends up crashing. This edge case 
            collision is very unlikely to occur, but is theoretically possible!

        See Also:
            create_script: Constructs this `Job`'s Slurm script.
            limit_check: Blocks until the Slurm active job limit will not be    
                surpassed by scheduling this job.
            wait_for_slurm_end: Periodically checks for this Slurm job to 
                finish.
        """

        logger.info("Attempting to schedule job...")

        if self.limit_conscious:
            logger.info("Limit conscious is enabled!")
            self.limit_check()

        command = ["sbatch", "--parsable", self.slurm_path]
        result = subprocess.run(command, capture_output = True, text = True, check = True)

        logger.info("Done!")
    
        # strip text to be safe
        self.job_id = result.stdout.strip()
        logger.info(f"Result: {result.stdout.strip()} | Job ID: {self.job_id}")

        return self.job_id

    def check(self):
        """Checks the current Slurm status of this `Job`.

        This method will **not** work if `schedule()` has not yet been called. 
        If the job's status is FAILED, NODE_FAIL, or OUT_OF_MEMORY, a warning 
        message is logged and the program halts execution, as any of these 
        statuses should require human intervention and investigation. Using 
        this `Job`'s `job_id` (obtained when `schedule()` is called) and this 
        `Job`'s "user" key in `param`, the following command is run\n
            sacct --format=State --noheader -P -X -j `job_id` -u `param["user"]`

        Returns:
            The current Slurm status code of this `Job`.

        See Also:
            wait_for_slurm_end: Periodically checks for this Slurm job to 
                finish.
        """
        logger.info(f"Attempting to view job {self.job_id}'s status...")

        # need to specify user to prevent potential job collisions
        command = ["sacct", "--format=State", "--noheader", "-P", "-X", "-j", self.job_id, "-u", self.param['user']]
        result = subprocess.run(command, capture_output = True, text = True, check = True)
    
        code = result.stdout.splitlines()[0]
        logger.info(f"Job {self.job_id}'s code: {code}")
    
        # automatically exit if smth bad happens
        if code == "FAILED":
            logger.critical(f"Slurm job {self.job_id} ended with state FAILED!")
            logger.critical("Ending process...")
            sys.exit()
    
        if code == "NODE_FAIL":
            logger.critical(f"Slurm job {self.job_id} ended with state NODE_FAIL!")
            logger.critical("Ending process...")
            sys.exit()
    
        if code == "OUT_OF_MEMORY":
            logger.critical(f"Slurm job {self.job_id} ended with state OUT_OF_MEMORY!")
            logger.critical("Ending process...")
            sys.exit()
    
        return code

    def add_reschedule_time(self):
        """Modifies this `Job`'s "time" key in `param` by adding 
        `reschedule_add`.

        Adds the current "time" `param` key and `reschedule_add` (which will 
        likely be set from the "time_inc" `param` key) with
        `add_time_strings()`. These should both be strings formatted like 
        "HH:MM:SS", as per Slurm's requirements. `param["time"]` is then set to 
        the sum of both time strings. In order to prepare for another
        `schedule()` call, the method `create_script()` is called again. This 
        will recreate the script used to run this `Job`, ensuring that the 
        updated `param["time"]` is applied. Additionally, various debug and 
        other information is logged. While it should generally be the case that 
        this method will be called after `create_script()` and `schedule()` 
        have been called at least once, it is not strictly required.
        
        Note:
            If the file at `template_path` or any keys in `param` have been 
            updated since the last time `create_script()` was called (if it has 
            been called), the behavior of the `Job` could change in minor or 
            major ways!

        See Also:
            add_time_strings: Adds two time strings formatted "HH:MM:SS" 
                together.
            create_script: Constructs this `Job`'s Slurm script.
        """
        add = self.reschedule_add
        curr = self.param['time']
        # make sure the job name will be incremented
        self.param['num'] = str(int(self.param['num']) + 1)
        total = add_time_strings(curr, add)
        logger.warning("Adding Slurm time for rescheduling!")
        logger.warning(f"Current: {curr} | Addition: {add} | Total: {total}")
        logger.warning(f"Setting parameter time config to be {total}...")
        self.param['time'] = total
        logger.warning("Done!")
        logger.warning("Overwriting Slurm script...")
        self.create_script()
        logger.warning("Done!")

    def wait_for_slurm_end(self, period = 120.0):
        """Periodically checks for this Slurm job to finish.

        This method blocks until the job's Slurm status becomes COMPLETED. If 
        the job enters the TIMEOUT status and `auto_reschedule` is True, the 
        methods `add_reschedule_time()` and `schedule()` will automatically be 
        called to restart the job with more time, and `wait_for_slurm_end()` 
        will be recursively called to ensure the program does not progress 
        until the rescheduled job finishes. This means that it is theoretically 
        possible to encounter a `RecursionError` if the `Job` attempts to 
        reschedule itself too many times. This should **never** happen, and 
        means that your `reschedule_add` and `param["time"]` are **far** too 
        low. If the job enters the TIMEOUT status and `auto_reschedule` is 
        False, the program will end execution, as a TIMEOUT would be considered 
        an unexpected behavior that would likely impact future stages of the 
        program. To periodically check the Slurm job's status, this method 
        periodically calls `check()`. Note that this requires that `schedule()` 
        has already been called on this object. Additionally, `check()` will 
        terminate the program if the Slurm job encounters the statuses of 
        FAILED, NODE_FAIL, or OUT_OF_MEMORY.

        Args:
            period: The period between Slurm checks, in seconds. Defaults to 
                120 seconds. This ensures that the Slurm API does not become 
                overloaded due to this program, but will likely impose a slight 
                wait before the program is able to continue after jobs finish.

        Note:
            If the `schedule()` method of this `Job` has not yet been called, 
            this method will automatically print an error message and return. 
            It assumes that this `Job`'s `job_id` value remains at its default 
            of "UNSCHEDULED", and will not catch this if it has been altered!

        See Also:
            check: Checks the current Slurm status of this `Job`.
            add_reschedule_time: Modifies this `Job`'s "time" key in `param` by 
                adding `reschedule_add`.
        """
        if self.job_id == "UNSCHEDULED":
            logger.error("This job has not been scheduled yet! Returning...")
            return

        finished = False

        while not finished:
            code = self.check()
            if code == "COMPLETED":
                finished = True
            if code == "TIMEOUT":
                logger.warning(f"Slurm job {self.job_id} timed out!")
                if self.auto_reschedule:
                    logger.info("Auto reschedule is ON!")
                    logger.info("Attempting to reschedule...")
                    self.timeouts += 1
                    self.add_reschedule_time()
                    self.schedule()
                    self.wait_for_slurm_end()
                else:
                    logger.critical("Auto reschedule is OFF!")
                    logger.critical("Ending process...")
                    sys.exit()

            time.sleep(period)

class BranchedJob(Job):
    """Represents a group of "branched" Slurm jobs.

    A branched Slurm job refers to any job that requires an extremely large 
    amount of parallel processing (> 500 jobs), which requires more than one 
    Slurm array. While Slurm arrays can handle arrays with large ranges (such 
    as "1-5000"), there is a limit to how many individual array numbers can be 
    specified (such as "1,2,3,4,5..."). This "term limit" is somewhere near 
    500; no issues have been encountered using this number. While a normal 
    `Job` could suffice when only a large array range is needed, if a more 
    complex array is required (one that is missing certain values, such as "1,4,
    6,10,12..."), `BranchedJob` should be used. It should **always** be used 
    when a Slurm array job of size 500 or larger must/might be rescheduled (the 
    `BranchedJob` equivalent of `auto_reschedule == True`). This class contains 
    a customizable function that allows for cleanup whenever the job is 
    rescheduled. It must also handle rescheduling on its own, if desired or 
    applicable. Unlike `Job`, which has an optional `param["array"]` parameter, 
    this class **requires** "array" to be a key in `param`. Additionally, it 
    must be a **list** of Slurm array strings, rather than a single string!
    
    The general lifecycle of a `BranchedJob` is the following:
    1. Initialization (`__init__()`)
    2. Script creation (`create_script()`)
    3. Scheduling (`schedule()`)
    4. Waiting for the job to end (`wait_for_slurm_end()`)
    5. Running the `callback` function. This must handle rescheduling on its 
        own, if desired or applicable.

    Attributes:
        job_id: This field is **unused** for `BranchedJob`s. Defaults to 
            "UNSCHEDULED". See `job_ids` for the `BranchedJob` equivalent.
        job_ids: A list of the Slurm job IDs for each branched job. Defaults to 
            an empty list when `schedule()` has not yet been called.\n
            NOTE: While Slurm job IDs are numerical values, this attribute 
            is a list of strings to allow for more simple string formatting.
        status: This field is **unused** for `BranchedJob`s. Defaults to 
            "UNSCHEDULED". See `statuses` for the `BranchedJob` equivalent.
        statuses: A list of the most recent Slurm statuses of each branched 
            job, such as PENDING, RUNNING, TIMEOUT, FAILED, NODE_FAIL, and 
            OUT_OF_MEMORY. Defaults to an empty list when `check()` has not yet 
            been called.
        template_path: An absolute path to the Slurm template script to 
            initialize when running `create_script()`, containing various 
            "template parameters". See `read_template()` for a description of 
            what template parameters are.
        param: The parameters to use to fill in the template. See `README.md` 
            and `running/auto_running/param.json` for more detailed information.
        slurm_path: The path to the Slurm script to run when `schedule()` is 
            called. The initialized template script from `template_path` will 
            be written here when `create_script()` is called. This path should end in ".sh". A temporary file will be created with instances of ".sh" removed and with "_no_array.sh" appended. This file will resolve most template parameters, but will leave "{ARRAY}", "{NUM}", and "{BRANCH}" until `schedule()` is called.
        timeouts: Can be used to record how many times this job has timed out. 
            Defaults to 0. Unlike `timeouts` in `Job`, this must be manually 
            updated in the `callback` function.
        auto_reschedule: This field is **unused** for `BranchedJob`s. See 
            `callback` for a way to implement auto rescheduling yourself.
            callback: A function that is called whenever all array jobs finish. 
            Since some array members may TIMEOUT while others are COMPLETED, 
            the Slurm code returned by `check()` is called "TIMEOUT". See `check
            ()` for more information. While `callback` may technically take any 
            arguments, it should be assumed that this `BranchedJob` object will 
            pass itself into the `callback`. This function can be an effective 
            way to replicate the `auto_reschedule` feature of `Job`. See 
            `scft_callback()` for an example that does this.
        reschedule_add: How much time to add when `add_reschedule_time()` is 
            called. This should be a string formatted like "HH:MM:SS". This 
            time will likely vary between jobs, but a general rule of thumb for 
            this value is 1/4 of the original time. Unlike `Job`, which 
            automatically calls `add_reschedule_time()` is `auto_reschedule` is 
            True, you must handle calling the method yourself in your 
            `callback` function if you choose to reschedule the array jobs with 
            more time.
        limit_conscious: Whether this BranchedJob should be "concious" about 
            Slurm's active jobs limit. If True, this BranchedJob will 
            periodically call `active_jobs()` when `schedule()` is called, 
            blocking the program until the job limit will not be surpassed. It 
            is highly recommended to set this to True, as it can prevent 
            potential crashes due to having too many active jobs. Only run the 
            program without the setting enabled when you are sure that there 
            will not be enough jobs to hit the limit.

    See Also:
        Job: Represents a Slurm job.
    """
    job_ids = []
    statuses = []
    callback = lambda *args, **kwargs: logger.info("No specified callback. Continuing program...")

    def print_attrs(self, param=False):
        """Logs all of this `BranchedJob` object's instance variables.
                
        This method is intended to be used for debugging purposes only.
        
        Args:
            param: Whether to print the param dict. This will likely be a very 
            largely block of text, and should only be enabled if examining 
            specific parameters is necessary.
        """
        logger.info(f"Job IDs: {self.job_ids}")
        logger.info(f"Statuses: {self.statuses}")
        super().print_attrs(param)

    def limit_check(self, array: str):
        """Blocks until the Slurm active job limit will not be surpassed by 
        scheduling an array job using `array`.
        
        This method waits 240 seconds between Slurm calls to avoid bogging down 
        the Slurm API. There is currently no argument to modify this, but 240s 
        should be a reasonable period for almost all use cases. This method is 
        automatically called by `schedule()` for each string in `param["array"]
        ` if `limit_conscious` is True. All strings in the `param["array"]` 
        list MUST obey the contract outlined by `array_vals()` to ensure that 
        they are valid Slurm array strings.

        Args:
            array: The Slurm array string to check. Must obey the contract 
                outlined by `array_vals()`; the string may only contain the 
                characters "0-9", "-", and ",". Each range must consist of a 
                number, a hyphen, and another number (such as "90-147"). The 
                entire string must only consist of comma-separated numbers and 
                ranges (such as "1,3-7,10,13").

        See Also:
            array_vals: Returns the amount of values present in a Slurm array.
            schedule: Schedules each branched Slurm job to run.
        """
        count = array_vals(array)

        num = active_jobs(self.param["user"])

        logger.info(f"Active jobs: {num} | Job(s) to add: {count}")

        if num + count < self.param["job_limit"]:
            logger.info(f"Count ({num + count}) does not exceed {self.param['job_limit']}! Continuing...")
            return
        else:
            logger.info(f"Count ({num + count}) exceeds {self.param['job_limit']}! Waiting...")
            time.sleep(240)
            self.limit_check(array = array)

    def schedule(self):
        """Schedules each branched Slurm job to run.
                
        This method will likely not work if `create_script()` has not yet been
        called. If `limit_conscious` is True, this method calls `limit_check()` 
        before scheduling **each** branched job to ensure that the Slurm active 
        job limit is not exceeded (see Note). This allows the method to begin 
        some branches before others and utilize a larger portion of the 
        available active job slots. Otherwise, the method will instantly 
        attempt to schedule all branches. To schedule the job, the following 
        command is run using a modified version of this `BranchedJob`'s 
        `slurm_path`\n
            sbatch --parsable `slurm_path`
        It is important to note that `schedule()` **modifies** the provided 
        `slurm_path`. `slurm_path` must end in ".sh"; `create_script()` makes a 
        temporary file with ".sh" removed and "_no_array.sh" appended to the 
        path. `schedule()` then uses this file when creating the final script 
        files. Each branch has its own filename with ".sh" removed and "_{i}.
        sh" appended, where {i} is the branch's array index within this 
        `BranchedJob`. `BranchedJob`'s implementation of `create_script()` 
        intentionally leaves three template parameters unresolved: "{ARRAY}", "
        {NUM}", and "{BRANCH}". This allows the {ARRAY} (which is used to 
        specify the Slurm array for the branch) and the {BRANCH} (which is used 
        to add a number to each branch's name to help differentiate between 
        them) template parameters to vary between branches. It also allows 
        {NUM} (which should be used in conjunction with `callback` functions to 
        specify the number of times this job has been run, similarly to 
        `timeouts`) to be modified between full runs without running 
        `create_script()` several times.
        
        Returns:
            A list containing the Slurm job IDs of each branch's job.

        Note:
            While it has not been observed, it may be possible for two 
            `BranchedJob`s or `Job`s to call `limit_check()` at a near enough 
            time to each other that both jobs determine it to be safe to 
            schedule themselves, yet one ends up crashing. This edge case 
            collision is very unlikely to occur, but is theoretically possible!

        See Also:
            create_script: Constructs this `BranchedJob`'s Slurm script.
            limit_check: Blocks until the Slurm active job limit will not be 
                surpassed by scheduling an array job using `array`.
            wait_for_slurm_end: Periodically checks for this `BranchedJob`'s 
                branches to finish.
        """
        for i, a in enumerate(self.param['array']):
            logger.info(f"Attempting to schedule job {i}...")

            if self.limit_conscious:
                logger.info("Limit conscious is enabled!")
                self.limit_check(array = a)

            logger.info(f"Prepping specific template...")
            init_template_file(f"{str(self.slurm_path).replace('.sh', '')}_no_array.sh",
                    f"{str(self.slurm_path).replace('.sh', '')}_{i}.sh", {"{ARRAY}": a, "{NUM}": f"{self.param['num']}", "{BRANCH}": str(i)})
            logger.info("Done!")

            command = ["sbatch", "--parsable", f"{str(self.slurm_path).replace('.sh', '')}_{i}.sh"]
            result = subprocess.run(command, capture_output = True, text = True, check = True)

            logger.info("Done!")
        
            # strip text to be safe
            self.job_ids.append(result.stdout.strip())
            # self.job_id should be "UNSCHEDULED"
            logger.info(f"Result: {result.stdout} | Job ID: {self.job_id}")

        logger.info(f"Scheduled {len(self.param['array'])} job(s) for all arrays!")

        return self.job_ids

    def create_script(self):
        """Constructs this `BranchedJob`'s Slurm script.
                
        First, `Job.read_template()` is called to procure a list of template 
        parameters from `template_path`. Then, the method iterates through each 
        parameter. As noted in `Job.read_template()`, any parameters containing 
        backslashes are automatically skipped, and their backslashes are 
        removed. Otherwise, the method attempts to match a valid parameter in 
        `param`. The conversion from template parameters to dict parameters is 
        to remove the curly braces and make the text all lowercase.
            Example: {MY_EXAMPLE_PARAMETER} -> "my_example_parameter"
        This method requires that all template parameters present at 
        `template_path` have a valid dict parameter in `param` to match to (see 
        Note). Finally, the method writes the finalized script that contains 
        the "filled in" parameters to this `Job`'s `slurm_path` (see Note). 

        Note:
            The template parameters "{ARRAY}", "{NUM}", and "{BRANCH}" are 
            excluded from this method. This method does **not** directly use 
            `slurm_path`, a temporary file is created with instances of ".sh" 
            removed and with "_no_array.sh" appended. This means that it is 
            necessary for `slurm_path` to end in ".sh". The final Slurm scripts 
            for each branch are created in `schedule()`.
        
        See Also:
            Job.read_template: Reads all template parameters from this `Job`'s 
                `template_path`.
            schedule: Schedules each branched Slurm job to run.
        """
        logger.info("Attempting to write template...")

        params = self.read_template()
        # remove array
        params.remove("{ARRAY}")
        # remove name
        params.remove("{NUM}")
        # remove branch
        params.remove("{BRANCH}")

        replacements = {}

        logger.info("Attempting to locate parameters...")

        for p in params:
            if "\\" in p:
                replacements[p] = p.replace("\\", "")
                continue

            # convert template parameters (styled like {MY_PARAM}) to
            # lowercase dict keys (styled like my_param)
            p_target = p.strip("{}").lower()
            # set each template parameter to its corresponding dict parameter
            replacements[p] = self.param[p_target]

        logger.info("Done!")

        init_template_file(self.template_path, f"{str(self.slurm_path).replace('.sh', '')}_no_array.sh", replacements)

    def check(self):
        """Checks the current Slurm status of each array member of each branch 
        of this `BranchedJob`.
        
        This method will **not** work if `schedule()` has not yet been called. 
        If any job's status is FAILED, NODE_FAIL, or OUT_OF_MEMORY, a warning 
        message is logged and the program halts execution, as any of these 
        statuses should require human intervention and investigation. Using 
        each ID in this `BranchedJob`'s `job_ids` (obtained when `schedule()` 
        is called) and this `BranchedJob`'s "user" key in `param`, the 
        following command is run\n
            sacct --format=State --noheader -P -X -j `job_id` -u `param["user"]`

        Returns:
            A list containing the current "overall" Slurm status code of this 
            `BranchedJob`'s branches. Each branch's array members are 
            individually evaluated and consolidated into four possible statuses 
            based on the following rules
                1. If all members have statuses of either TIMEOUT or COMPLETED, 
                returns TIMEOUT.
                2. If all members have statuses of either TIMEOUT, COMPLETED, 
                or PENDING, returns PENDING.
                3. If all members have statuses of either TIMEOUT, COMPLETED, 
                or RUNNING, retunrs RUNNING.
                4. Otherwise, returns PENDING_AND_RUNNING.

        See Also:
            wait_for_slurm_end: Periodically checks for this `BranchedJob`'s 
                branches to finish.
        """
        for i, j in enumerate(self.job_ids):
            logger.info(f"Attempting to view job {j} (branch index {i})'s status...")

            command = ["sacct", "--format=State", "--noheader", "-P", "-X", "-j", j, "-u", self.param['user']]
            # this will return a line for each array job
            result = subprocess.run(command, capture_output = True, text = True, check = True)

            code = "UNKNOWN"

            constituents = []

            all_run = True
            all_pend = True
            all_done = True

            for c in result.stdout.splitlines():
                # automatically exit if smth bad happens
                if c == "FAILED":
                    logger.critical(f"Slurm job {j} (branch index {i}) has a constituent that ended with state FAILED!")
                    logger.critical("Ending process...")
                    sys.exit()
            
                if c == "NODE_FAIL":
                    logger.critical(f"Slurm job {j} (branch index {i}) has a constituent that ended with state NODE_FAIL!")
                    logger.critical("Ending process...")
                    sys.exit()
            
                if c == "OUT_OF_MEMORY":
                    logger.critical(f"Slurm job {j} (branch index {i}) has a constituent that ended with state OUT_OF_MEMORY!")
                    logger.critical("Ending process...")
                    sys.exit()

                if not c in constituents:
                    constituents.append(c)

                if not (c == "COMPLETED" or c == "TIMEOUT"):
                    all_done = False

                if not (c == "COMPLETED" or c == "TIMEOUT" or c == "PENDING"):
                    all_pend = False

                if not (c == "COMPLETED" or c == "TIMEOUT" or c == "RUNNING"):
                    all_run = False

            if all_done:
                code = "TIMEOUT"

            elif all_pend:
                code = "PENDING"

            elif all_run:
                code = "RUNNING"

            else:
                code = "PENDING_AND_RUNNING"

            # code = result.stdout.splitlines()[0]
            logger.info(f"Job {j} (branch index {i})'s code: {code}")

            # make sure to append it instead of setting the
            # value if the index doesnt exist yet
            if 0 <= i < len(self.statuses):
                self.statuses[i] = code
            else:
                self.statuses.append(code)
                if not (0 <= i < len(self.statuses)):
                    logger.warning(f"Code {code} not added to index {i} of statuses (job {j}, branch index {i}).")
            logger.info(f"Added code {code} to statuses!")
        
        return self.statuses

    def wait_for_slurm_end(self, period = 240.0):
        """Periodically checks for this `BranchedJob`'s branches to finish.
        
        This method blocks until all branches of this `BranchedJob` obtain 
        overall status codes of TIMEOUT. The `callback` function is then 
        automatically called. This can be used to perform something similar to 
        `Job`'s `auto_reschedule`, or can be used for other cleanup. See 
        `scft_callback()` for an example of the former. To periodically check 
        the Slurm job's status, this method periodically calls `check()`. Note 
        that this requires that `schedule()` has already been called on this 
        object. Additionally, `check()` will terminate the program if any 
        branch's array members encounter the statuses of FAILED, NODE_FAIL, or 
        OUT_OF_MEMORY.

        Args:
            period: The period between Slurm checks, in seconds. Defaults to 
                240 seconds. This ensures that the Slurm API does not become 
                overloaded due to this program, but will likely impose a slight 
                wait before the program is able to continue after jobs finish.

        See Also:
            check: Checks the current Slurm status of each array member of each 
                branch of this `BranchedJob`.
            Job.add_reschedule_time: Modifies this `Job`'s "time" key in 
                `param` by adding `reschedule_add`.
            scft_callback: Reschedules `job` if any SCFT calculations are left 
                in its `param["job_dir_name"]` directory, and waits until the 
                rescheduled `job` finishes.
        """

        finished = False

        while not finished:
            finished = True
            codes = self.check()
            for c in codes:
                # iterate over all codes to see if they're done
                if not (c == "TIMEOUT"):
                    finished = False

            time.sleep(period)

        # execute the callback function
        self.callback(self)

def scft_callback(job: BranchedJob):
    """Reschedules `job` if any SCFT calculations are left in its
    `param["job_dir_name"]` directory, and waits until the rescheduled `job` 
    finishes.
    
    This function is intended to be used as a callback for a `BranchedJob` object, and is specifically designed for SCFT trials. Despite its specific dedsign for running SCFT, it can be summarized into a series of processes that can commonly be applied to achieve the effect of `auto_reschedule` in the `Job` class
        1. Check if the job must be rescheduled (accomplished with 
        `scft_array_timeout_check()`).
        2. Manually reset/prepare certain attributes of the `BranchedJob` 
        object.
        3. Add extra time for the rescheduled jobs (accomplished with
        `add_reschedule_time()`).
        4. Schedule the new jobs (accomplished with `schedule()`).
        5. Wait for the new jobs to finish (accomplished with   
        `wait_for_slurm_end()`).
        6. Recursively call this function until there are no more jobs that 
        need to be rescheduled (accomplished as part of
        `wait_for_slurm_end()`).
        
    Args:
        job: The `BranchedJob` to run the callback for. Calling this function 
            will be automatically handled if this function is set as a 
            `BranchedJob` object's `callback` attribute.

    See Also:
        BranchedJob: Represents a group of "branched" Slurm jobs.
        scft_array_timeout_check: Checks individual SCFT `log` files to locate 
            calculations that have not finished/timed out.
    """
    # use code from print_dirs.py to find which ones are left, in array form
    left = scft_array_timeout_check(str(Path(job.param['abs_path']) / job.param['name'] / job.param['job_dir_name']))

    # exit early if there's nothing left to avoid getting stuck in a loop
    if len(left) == 0:
        return

    # override existing arrays
    job.param['array'] = left

    # prepare parameters for next run to be safe
    job.timeouts += 1
    job.job_ids = []
    job.statuses = []

    # make sure to increase time!!!
    job.add_reschedule_time()

    # schedule and wait
    job.schedule()
    job.wait_for_slurm_end()

def scft_array_timeout_check(dir: str) -> list[str]:
    """Checks individual SCFT `log` files to locate calculations that have not 
    finished/timed out.
     
    This function calls `run_scft.get_state_cat()` to obtain the status of each 
    calculation based on their SCFT `log` files. This function's code was taken 
    from print_dirs.py, a program used as part of this repository's manual 
    implementation.

    Args:
        dir: An absolute path to the directory to check. This directory should 
            only contain subdirectories with numerical names ("1", "2", "3", 
            etc.).

    Returns:
        A list of strings containing comma-separated numerical directory names 
        (such as ["1,2,3...", "501,502,503..."]). Each string contains at most 
        500 values to ensure that arrays do not exceed Slurm's limits.
    """

    # force certain parameters to avoid having to modify the
    # original code and allow for potential future changes
    target_dir = Path(dir)
    num = True
    rev = True
    debug = False
    groups = 500

    out_strs = []
    total_dirs = 0

    dir_amt = 0
    out_str = ""

    for d in sorted(target_dir.iterdir(), key = lambda d: int(d.stem) if num else d):
        if dir_amt >= groups:
            logger.info(f"DIR AMT reached! (dir_amt: {dir_amt}, groups: {groups})")
            if len(out_str) > 1:
                out_str = out_str.rstrip(",")
            if debug:
                logger.debug(out_str + "\n")
            out_strs.append(out_str)
            total_dirs += dir_amt
            dir_amt = 0
            out_str = ""
        if d.is_dir():
            if rev:
                log = d / "log"

                state = run_scft.get_state_cat(str(d), debug = debug)
                if debug:
                    logger.debug(f"{d.name}'s state is: {state}")
                
                # only add if calc is not done/has not finished
                # also exclude ERR values as those likely hint at larger issues and should NOT be run
                if state == "WARN":
                    out_str += d.name + ","
                    dir_amt += 1

                # log message if there is an error
                if state == "ERR":
                    logger.error(f"{d.name}'s state is ERR! Skipping")

            else:
                out_str += d.name + ","
                dir_amt += 1

        else:
            logger.error(f"{d.name} is not a directory!")

    if out_str != "":
        out_strs.append(out_str.rstrip(","))
    total_dirs += dir_amt

    if len(out_str) > 1:
        out_str = out_str.rstrip(",")

    for string in out_strs:
        logger.info(string)
    logger.info(f"Final directory amount: {dir_amt}\nTotal directory amount: {total_dirs}")

    return out_strs

def deep_merge(dict_1: dict, dict_2: dict, recursive = False) -> dict:
    """Merges two dicts "deeply".\n
    
    Any individual keys of `dict_1` and `dict_2` are preserved, but shared keys 
    preserve only the value of `dict_2`. Unlike the built-in Python merge (|)
    operator, this function finds instances of shared keys among the two dicts 
    where both values are nested dicts. Instead of only preserving the value of 
    `dict_2`, as it would with the merge operator, the program merges the two 
    dicts. If recursive is True, the program searches both nested dicts for any 
    duplicate keys with even further nested dicts, properly combining them 
    until the dicts have no more shared dict keys.
    
    Args:
        dict_1: The dict to merge to.
        dict_2: The dict to merge onto `dict_1`.
        recursive: Whether to recursively search for further-nested dicts.

    Returns:
        The deeply-merged dict.
    """
    out = dict_1.copy()

    # this logic is a little bit overengineered, but should get the job done
    for k, v in dict_2.items():
        if k in dict_1:
            if isinstance(v, dict) and isinstance(dict_1[k], dict):
                if recursive:
                    out[k] = deep_merge(dict_1[k], v, recursive)
                else:
                    out[k] = out[k] | v
            else:
                out[k] = v
        else:
            out[k] = v

    return out

"""The following functions were "ported" from `scft_helpers.py`. Their 
parameters and functions have been slightly modified to allow for more succinct 
interactions with the contents of `main()`.
"""

def prep_scft_1(run_path: Path, co_gans_path: Path, param: dict):
    """Prepares subdirectories to be run through SCFT step 1 using a directory 
    of GAN guesses.
    
    Originally from `scft_helpers.py` (name PREP_SCFT_1, number 0). This 
    provides a more simple interface for using the function
    `run_scft.prepare_files()`.

    Args:
        run_path: A path to a directory containing the directory 
            "gan_guesses" (with 5000 guesses named "guess_1.rf" through 
            "guess_5000.rf").
        co_gans_path: A path to your CO_GANs_SCFT repository clone (in other 
            words, the parent of the parent directory of this file's location, 
            or `auto_running/../..`).
        param: A dictionary containing parameters. This function requires a 
            nested dictionary with a key of "scft_1" that contains keys 
            "param_path", "command_path", and "run_path". These should be 
            relative paths to SCFT param, command, and run files, respectively, 
            from `co_gans_path`.
    """
    logger.info("[HELPER] PREP_SCFT_1 (0)")
    # prepare files
    run_scft.prepare_files(in_path = str(run_path / "gan_guesses"),
            out_path = str(run_path / "scft_1"),
            out_name = "rgrid.rf",
            param_path = str(co_gans_path / "CO_GANs_SCFT" / param['scft_1']['param_path']),
            command_path = str(co_gans_path / "CO_GANs_SCFT" / param['scft_1']['command_path']),
            run_path =  str(co_gans_path / "CO_GANs_SCFT" / param['scft_1']['run_path']),
            debug = False)

def scft_1_to_csv(run_path: Path):
    """Collects SCFT convergence data from the directory "scft_1" and writes it 
    to a CSV file.

    Originally from `scft_helpers.py` (name SCFT_1_TO_CSV, number 1). This 
    provides a more simple interface for using the function
    `run_scft.to_csv_num()`.
    
    Args:
        run_path: A path to a directory containing the directory "scft_1", 
            which contains subdirectories with the numerical names "1" through 
            "5000".
    """
    logger.info("[HELPER] SCFT_1_TO_CSV (1)")
    # combine data to CSV file
    run_scft.to_csv_num(dir_path = str(run_path / "scft_1"),
            num_start = 1,
            num_end = 5000,
            output = str(run_path / "data/scft_1.csv"),
            debug = False)

def scft_1_conv(run_path: Path, param: dict):
    """Prints SCFT step 1 convergence data with optional detailed information.

    Originally from `scft_helpers.py` (name SCFT_1_CONV, number 2). This 
    function runs `run_scft.calc_state()` for each SCFT directory in the 
    subdirectory "scft_1" of `run_path`, then tallies up the various states of 
    the calculations and logs them.

    Args:
        run_path: A path to a directory containing the directory "scft_1", 
            which contains subdirectories with the numerical names "1" through 
            "5000".
        param: A dictionary containing parameters. This function requires a    
            nested dictionary "scft_1" that contains the key "detailed_conv", 
            which should be a boolean value. This is used to determine whether 
            more detailed information should be logged.
    """
    logger.info("[HELPER] SCFT_1_CONV (2)")
    data = {
        "suc":  0, # all in group SUC
        "conv": 0, # SUC_CONV
        "fin":  0, # SUC_MAX_ITER and SUC_NO_CONV
        "iter": 0, # SUC_MAX_ITER
        "nocv": 0, # SUC_NO_CONV
        "warn": 0, # all in group WARN
        "log":  0, # WARN_NO_LOG
        "noit": 0, # WARN_NO_ITER
        "unf":  0, # WARN_NOT_FIN
        "err":  0  # ERR_NO_DIR
    }

    for d in sorted((run_path / "scft_1").iterdir(), key = lambda d: int(d.stem)):
        state = run_scft.calc_state(d.absolute(), debug = False)

        match state:
            # group SUC
            case "SUC_CONV":
                data["suc"] += 1
                data["conv"] += 1 
            case "SUC_MAX_ITER":
                data["suc"] += 1
                data["fin"] += 1
                data["iter"] += 1
            case "SUC_NO_CONV":
                data["suc"] += 1
                data["fin"] += 1
                data["nocv"] += 1
            # group WARN
            case "WARN_NO_LOG":
                data["warn"] += 1
                data["log"] += 1
            case "WARN_NO_ITER":
                data["warn"] += 1
                data["noit"] += 1 
            case "WARN_NOT_FIN":
                data["warn"] += 1
                data["unf"] += 1 
            # group ERR
            case "ERR_NO_DIR":
                data["err"] += 1
    
    # SUC
    logger.info(f"Finished (total):           {data['suc']}")
    logger.info(f"Finished (converged):       {data['conv']}")
    logger.info(f"Finished (not converged):   {data['fin']}")
    if param['scft_1']['detailed_conv']:
        logger.info(f"Finished (max iterations):  {data['iter']}")
        logger.info(f"Finished (no convergence):  {data['nocv']}")

    # WARN
    logger.info(f"Unfinished (total):         {data['warn']}")
    if param['scft_1']['detailed_conv']:
        logger.info(f"Unfinished (no log):        {data['log']}")
        logger.info(f"Unfinished (no iterations): {data['noit']}")
        logger.info(f"Unfinished (iterations):    {data['unf']}")

    # ERR
    logger.info(f"Error (no directory):       {data['err']}")

def scft_1_time(run_path: Path, param: dict):
    """**Prints** some basic information about the amount of time it took to 
    complete SCFT step 1 calculations.

    Originally from `scft_helpers.py` (name SCFT_1_TIME, number 3). This 
    provides a more simple interface for using the function
    `run_scft.review_csv_timings()`. It is **STRONGLY RECOMMENDED** that you do 
    not use this function unless absolutely necessary, as this function's 
    information will not be directly logged to this program's log file due to 
    how `run_scft.review_csv_timings()` works. Additionally, there is a 
    semi-frequent edge case that causes the program to crash when it attempts 
    to parse a time value with no fractional second component (just "HH:MM:SS" 
    instead of "HH:MM:SS.sss"). This occurs when a recorded time is written to 
    the timings CSV file on the perfect second; rather than printing ".000", 
    the fractional second is simply omitted. There is currently no obvious easy 
    fix for this without significantly modifying well-established code and 
    potentially resulting in larger implications, so this function is never 
    actually called in `main()`.

    Args:
        run_path: A path to a directory containing the subdirectory "data" that 
            has a properly-formatted CSV file named "scft_1_timings.csv".
        param: A dictionary containing parameters. This function requires a    
            nested dictionary "scft_1" that contains the key "sec_div", which 
            refers to the amount of seconds to "block" various times into. For 
            example, a "sec_div" of 300 would mean that all times from 0-299 
            seconds make up one "block", while all times between 300-599 
            seconds make up a second block.
    """
    logger.info("[HELPER] SCFT_1_TIME (3)")
    run_scft.review_csv_timings(str(run_path / "data/scft_1_timings.csv"), sec_div = param["scft_1"]["sec_div"], debug = False)

def prep_scft_2(run_path: Path, co_gans_path: Path, param: dict):
    """Prepares subdirectories to be run through SCFT step 2 using a directory 
    of SCFT step 1 calculations.
    
    Originally from `scft_helpers.py` (name PREP_SCFT_2, number 3). This 
    provides a more simple interface for using the function
    `run_scft.prepare_files_second()` and determining which SCFT step 1 
    calculations converged (completed using `run_scft.read_csv_col()` and 
    `run_scft.find_true_names()`). Additionally, it fixes `w.bf` files in 
    preparation for SCFT step 2 with the function `run_scft.save_w_basis_dir()`.

    Args:
        run_path: A path to a directory containing the directory "scft_1" (with 
            5000 guess directories named "1" through "5000"). `run_path` must 
            also contain a subdirectory named `data` with a properly-formatted 
            CSV file named `scft_1.csv` (see `scft_1_to_csv()`).
        co_gans_path: A path to your CO_GANs_SCFT repository clone (in other 
            words, the parent of the parent directory of this file's location, 
            or `auto_running/../..`).
        param: A dictionary containing parameters. This function requires a 
            nested dictionary with a key of "scft_2" that contains keys 
            "param_path", "command_path", and "run_path". These should be 
            relative paths to SCFT param, command, and run files, respectively, 
            from `co_gans_path`.

    See Also:
        scft_1_to_csv: Collects SCFT convergence data from the directory 
            "scft_1" and writes it to a CSV file.
    """
    logger.info("[HELPER] PREP_SCFT_2 (4)")
    # read names of each initial guess (should be 1-250) and whether they converged
    names = run_scft.read_csv_col(in_path = str(run_path / "data/scft_1.csv"), 
                                  col = "name", debug = False)
    
    # make sure to cast string boolean values as booleans - requires more complex logic
    # as bool() method considers any non-empty str True
    conv = run_scft.read_csv_col(in_path = str(run_path / "data/scft_1.csv"), col = "converged",
                data_lambda = lambda text: True if text == "True" else False, debug = False)

    # get all guesses that converged with step 1
    conv_names = run_scft.find_true_names(bools = conv, names = names)

    # prepare for second SCFT pass
    run_scft.prepare_files_second(in_path = str(run_path / "scft_1"), dir_names = conv_names,
                out_path = str(run_path / "scft_2"),
                param_path = str(co_gans_path / "CO_GANs_SCFT" / param['scft_2']['param_path']),
                command_path = str(co_gans_path / "CO_GANs_SCFT" / param['scft_2']['command_path']),
                run_path =  str(co_gans_path / "CO_GANs_SCFT" / param['scft_2']['run_path']),
                debug = False)

    logger.info("[HELPER] FIX_W_BASIS (4.5)")

    # this uses the more advanced save_w_basis_dir() rather than the outdated fix_w_basis_dir()
    # fix w.bf files for second SCFT pass
    run_scft.save_w_basis_dir(in_dir = str(run_path / "scft_2"), debug = False)

def scft_2_to_csv(run_path: Path):
    """Collects SCFT convergence data from the directory "scft_2" and writes it 
    to a CSV file.

    Originally from `scft_helpers.py` (name SCFT_2_TO_CSV, number 5). This 
    provides a more simple interface for using the function
    `run_scft.to_csv_num()`.
    
    Args:
        run_path: A path to a directory containing the directory "scft_2", 
            which only has some subdirectories with the numerical names 
            containing some, but not necessarily all, of the numbers "1" 
            through "5000".
    """
    logger.info("[HELPER] SCFT_2_TO_CSV (5)")
    # combine data to CSV file
    run_scft.to_csv_num(dir_path = str(run_path / "scft_2"), num_start = 1, num_end = 5000,
                        output = str(run_path / "data/scft_2.csv"), debug = False)

def scft_2_conv(run_path: Path, param: dict):
    """Prints SCFT step 2 convergence data with optional detailed information.
    
    Originally from `scft_helpers.py` (name SCFT_2_CONV, number 6). This 
    function runs `run_scft.calc_state()` for each SCFT directory in the subdirectory "scft_2" of `run_path`, then tallies up the various states of the calculations and logs them.

    Args:
        run_path: A path to a directory containing the directory "scft_2", 
            which contains subdirectories with the some, but not necessarily 
            all, of the numerical names "1" through "5000".
        param: A dictionary containing parameters. This function requires a    
            nested dictionary "scft_2" that contains the key "detailed_conv", 
            which should be a boolean value. This is used to determine whether 
            more detailed information should be logged.
    """
    logger.info("[HELPER] SCFT_2_CONV (6)")
    data = {
        "suc":  0, # all in group SUC
        "conv": 0, # SUC_CONV
        "fin":  0, # SUC_MAX_ITER and SUC_NO_CONV
        "iter": 0, # SUC_MAX_ITER
        "nocv": 0, # SUC_NO_CONV
        "warn": 0, # all in group WARN
        "log":  0, # WARN_NO_LOG
        "noit": 0, # WARN_NO_ITER
        "unf":  0, # WARN_NOT_FIN
        "err":  0  # ERR_NO_DIR
    }

    for d in sorted((run_path / "scft_2").iterdir(), key = lambda d: int(d.stem)):
        state = run_scft.calc_state(d.absolute(), debug = False)

        match state:
            # group SUC
            case "SUC_CONV":
                data["suc"] += 1
                data["conv"] += 1 
            case "SUC_MAX_ITER":
                data["suc"] += 1
                data["fin"] += 1
                data["iter"] += 1
            case "SUC_NO_CONV":
                data["suc"] += 1
                data["fin"] += 1
                data["nocv"] += 1
            # group WARN
            case "WARN_NO_LOG":
                data["warn"] += 1
                data["log"] += 1
            case "WARN_NO_ITER":
                data["warn"] += 1
                data["noit"] += 1 
            case "WARN_NOT_FIN":
                data["warn"] += 1
                data["unf"] += 1 
            # group ERR
            case "ERR_NO_DIR":
                data["err"] += 1

    # SUC
    logger.info(f"Finished (total):           {data['suc']}")
    logger.info(f"Finished (converged):       {data['conv']}")
    logger.info(f"Finished (not converged):   {data['fin']}")
    if param['scft_2']['detailed_conv']:
        logger.info(f"Finished (max iterations):  {data['iter']}")
        logger.info(f"Finished (no convergence):  {data['nocv']}")

    # WARN
    logger.warning(f"Unfinished (total):         {data['warn']}")
    if param['scft_2']['detailed_conv']:
        logger.warning(f"Unfinished (no log):        {data['log']}")
        logger.warning(f"Unfinished (no iterations): {data['noit']}")
        logger.warning(f"Unfinished (iterations):    {data['unf']}")

    # ERR
    logger.error(f"Error (no directory):        {data['err']}")


def scft_2_time(run_path: Path, param: dict):
    """**Prints** some basic information about the amount of time it took to 
    complete SCFT step 2 calculations.

    Originally from `scft_helpers.py` (name SCFT_2_TIME, number 7). This 
    provides a more simple interface for using the function
    `run_scft.review_csv_timings()`. It is **STRONGLY RECOMMENDED** that you do 
    not use this function unless absolutely necessary, as this function's 
    information will not be directly logged to this program's log file due to 
    how `run_scft.review_csv_timings()` works. Additionally, there is a 
    semi-frequent edge case that causes the program to crash when it attempts 
    to parse a time value with no fractional second component (just "HH:MM:SS" 
    instead of "HH:MM:SS.sss"). This occurs when a recorded time is written to 
    the timings CSV file on the perfect second; rather than printing ".000", 
    the fractional second is simply omitted. There is currently no obvious easy 
    fix for this without significantly modifying well-established code and 
    potentially resulting in larger implications, so this function is never 
    actually called in `main()`.

    Args:
        run_path: A path to a directory containing the subdirectory "data" that 
            has a properly-formatted CSV file named "scft_2_timings.csv".
        param: A dictionary containing parameters. This function requires a    
            nested dictionary "scft_2" that contains the key "sec_div", which 
            refers to the amount of seconds to "block" various times into. For 
            example, a "sec_div" of 300 would mean that all times from 0-299 
            seconds make up one "block", while all times between 300-599 
            seconds make up a second block.
    """
    logger.info("[HELPER] SCFT_2_TIME (7)")
    run_scft.review_csv_timings(str(run_path / "data/scft_2_timings.csv"), sec_div = param["scft_2"]["sec_div"], debug = False)

def unique_soln(run_path: Path):
    """Clusters converged SCFT step 2 calculations into groups based on their  
    free energy values.

    Originally from `scft_helpers.py` (name UNIQUE_SOLN, number 8). This 
    provides a more simple interface for reading CSV data and using the function
    `run_scft.find_neighbors()` with the CSV file's free energy values in both 
    the original and sorted order (from lowest to highest free energy value). 
    The amount of clusters represents a likely "baseline" value for the number 
    of unique solutions present; it is potentially possible that more unique 
    solutions exist that must be categorized with manual analysis. While the 
    number of clusters in the original order of the data is given, the sorted 
    order should always produce slightly more clusters and is preferred.
    
    Args:
        run_path: A path to a directory containing the directory "data", 
            which must contain a properly-formatted CSV file named "scft_2.csv" 
            (see `scft_2_to_csv()`).

    See Also:
        scft_2_to_csv: Collects SCFT convergence data from the directory 
            "scft_2" and writes it to a CSV file.
    """
    logger.info("[HELPER] UNIQUE_SOLN (8)")
    data = run_scft.read_csv_col(str(run_path / "data/scft_2.csv"), "free_energy", lambda text: float(text), True)
    clusters = run_scft.find_neighbors(data = data, excluded_vals = [-1], const = 0, tol_debug = False, debug = False)

    sorted_clusters = run_scft.find_neighbors(data = sorted(data), excluded_vals = [-1], const = 0, tol_debug = False, debug = False)

    logger.info(f"Number of clusters (original order): {len(clusters)}")
    logger.info(f"Number of clusters (sorted order): {len(sorted_clusters)}")

def load_params(paths: list[str]) -> dict:
    """Attempts to load JSON parameters from all file paths in the list `paths`.

    This can be used to easily override a few JSON parameters while
    keeping most of the original defaults intact. Additionally, this function 
    utilizes `deep_merge()`. This allows different files to have nested dicts 
    that are only partially merged, rather than completely merged!
    
    Args:
        paths: A list of all paths to the files to read. All files **must** be 
            properly formatted JSON files! The `main()` function of this 
            program uses sys.argv[2:] by default. If `len(paths) == 0`, the 
            program will end execution.

    Note: Any duplicate parameters in later files will automatically override
        existing duplicates from earlier files. For example, if `paths[0]`, 
        `paths[1]`, and `paths[2]` all have a non-dict key "example", the the 
        value of `paths[0]["example"]` will first be replaced by `paths[1]
        ["example"]` before finally being replaced by `paths[2]["exmaple"]`.

    Returns:
        A deeply-merged copy of all JSON dictionaries present in the files of 
        `paths`.

    See Also:
        deep_merge: Merges two dicts "deeply".
    """
    # make sure there are files
    if len(paths) != 0:
        logger.info(f"{len(paths)} parameter files detected.")
        params = []

        for p in paths:
            logger.info(f"Attempting to read input file at {p} for custom parameters.")
            with open(p, "r") as f:
                params.append(json.load(f))

        param = params[0]

        for p in params:
            param = deep_merge(param, p, True)

        return param

    else:
        # end program if nothing is inputted
        logger.critical("No parameter file detected.")
        logger.critical("Ending program...")
        sys.exit()

def write_step(step: int, step_path: Path, stop_step: int):
    """Updates a `step` file.
    
    This is used by this program's `main()` function to keep track of what step 
    it is on. This is helpful in the event of program crashes and job timeouts.
    
    Args:
        step: The step to write. To increment the step, this should usually be 
            the contents of `step_path` plus one.
        step_path: A `pathlib.Path` object containing a path to the `step` file 
            to write to.
        stop_step: The step to end execution on. If `step == stop_step`, the 
            program will log a message and automatically exit. This is useful 
            for debugging and when only attempting to run certain parts of the 
            program.

    Returns:
        The value of `step`.
    """
    logger.info(f"Updating step to {step}")
    step_path.write_text(str(step))
    if step == stop_step:
        logger.warning(f"Stop step {stop_step} had been reached!")
        logger.warning("Ending program...")
        sys.exit()

    return step

def main():
    """The main function for this program.
    
    This function outlines an entire GAN-through-SCFT workflow. If you would 
    like to use the utilities of `Job` and `BranchedJob`, it is recommended 
    that you modify this function (or add a similar one, such as `main_2()`). 
    If you would like to modify parts of the GAN-through-SCFT workflow, it is 
    recommended that you modify only this function if necessary.
    
    Note:
        Steps 0 and 1 have not yet been tested!
    """
    # load JSON parameters
    # using sys.argv for now

    logging.basicConfig(level = logging.INFO, filename = sys.argv[1], format='%(asctime)s [%(levelname)s] %(message)s')

    param = load_params(sys.argv[2:])

    main_param = param['main']

    run_path = Path(main_param['abs_path']) / main_param['name']
    co_gans_path = Path(main_param['co_gans_path'])
    move_path = Path(main_param['move_path'])

    main_paths = {
        "run_path": run_path,
        "co_gans_path": co_gans_path,
        "move_path": move_path
    }

    logger.info("Attempting to load run_scft...")
    # add path using param file
    sys.path.append(str(co_gans_path / "CO_GANs_SCFT/running"))
    logger.info(f"Appended {(co_gans_path / 'CO_GANs_SCFT.running')} to Python search path!")

    # make sure other functions can access it
    global run_scft

    import run_scft

    # run_scft.set_basic_config(sys.argv[1].rstrip(".txt") + "_run_scft.txt", None)

    logger.info("Successfully loaded run_scft!")

    step = 0

    if main_param['check_step']:
        logger.info("Attempting to locate step file...")
        step_path = (run_path / "step")
        if step_path.is_file():
            logger.info("Found step file!")
            step = int(step_path.read_text())
            logger.info(f"Step: {step}")

        else:
            logger.info("No step file found. Defaulting to step 0...")

    stop_step = main_param['stop_step']
    logger.info(f"Stopping at step {stop_step}")

    # basic init - THIS STEP HAS NOT BEEN TESTED
    if step == 0:
        # make run directory if it doesnt exist already
        if not run_path.exists():
            run_path.mkdir(parents = True, exist_ok = True)

        # copy 
        shutil.copy(param['data_path'], str(run_path / "data.pt"))

        step = write_step(step + 1, run_path / "step", stop_step)

    # GAN stuff - THIS STEP HAS NOT BEEN TESTED
    if step == 1:
        # init gan train job object
        train_job = Job(co_gans_path / "CO_GANs_SCFT/running/auto_running/train_template.sh",
                        param['train']['slurm'] | param['train'] | main_param,
                        run_path / "train.sh", True, True)

        # init script file with parameters
        train_job.create_script()

        # run and wait
        train_job.schedule()
        train_job.wait_for_slurm_end()

        step = write_step(step + 1, run_path / "step", stop_step)

    # locating the model to use + generating guesses
    if step == 2:
        # use manually inputted model if enabled
        if param['gen']['use_absolute_model']:
            logger.info("Absolute model usage is enabled!")
            logger.info("Attempting to load from param...")
            target_model = param['gen']['absolute_model_path']

        else:
            logger.info("Absolute model usage is disabled!")
            logger.info("Attempting to search for most recently modified Gweights file...")
            # find latest model file
            time_sorted_models = sorted([f for f in (run_path / "model").iterdir() if f.is_file()], key = lambda x: x.stat().st_mtime)
            target_model = ""

            for f in time_sorted_models:
                if f.name.startswith("Gweights"):
                    logger.info(f"Last modified Gweights file: {f.name}")
                    target_model = f.name
                    break

        if target_model == "":
            logger.critical("No model found!")
            logger.critical("Ending program...")
            sys.exit()

        logger.info(f"Found model {target_model}!")
        
        logger.info("Attempting to generate guesses...")
        # init generation job object
        gen_job = Job(co_gans_path / "CO_GANs_SCFT/running/auto_running/generate_template.sh",
                    param['gen']['slurm'] | param['gen'] | main_param | {"gweights": target_model},
                    run_path / "generate.sh", True, True)

        # init script file with parameters
        gen_job.create_script()

        # schedule and wait
        gen_job.schedule()
        gen_job.wait_for_slurm_end()

        logger.info("Successfully generated guesses!")

        # move data.pt and model if enabled
        if main_param['move']:
            logger.info("Moving is enabled!!!")
            logger.info(f"Making directories for move path at {move_path}")
            move_path.mkdir(parents = True, exist_ok = True)
            logger.info(f"Moving data.pt ({run_path / 'data.pt'}) to {move_path}")
            shutil.move(run_path / "data.pt", move_path)
            logger.info(f"Moving model ({run_path / 'model'}) to {move_path}")
            shutil.move(run_path / "model", move_path)

        step = write_step(step + 1, run_path / "step", stop_step)

    # Step 3: init SCFT step 1
    if step == 3:
    # initialize SCFT step 1 directories
        prep_scft_1(run_path, co_gans_path, param)
        
        # move gan_guesses if enabled
        if main_param['move']:
            logger.info(f"Moving gan_guesses ({run_path / 'gan_guesses'}) to {move_path}")
            shutil.move(run_path / "gan_guesses", move_path)

        step = write_step(step + 1, run_path / "step", stop_step)

    # Step 4: Run SCFT step 1 run_some job
    if step == 4:
        scft_1_some_job = BranchedJob(str(co_gans_path / "CO_GANs_SCFT/running/auto_running/scft_some_template.sh"),
                                param['scft_1']['slurm'] | param['scft_1'] | main_param, str(run_path / "scft_some.sh"), False, True)

        # init script
        scft_1_some_job.create_script()

        # schedule and wait
        # as this uses the default callback function, it should only run once
        scft_1_some_job.schedule()
        scft_1_some_job.wait_for_slurm_end()

        step = write_step(step + 1, run_path / "step", stop_step)

    # Step 5: Run SCFT step 1
    if step == 5:
        # use code from print_dirs.py to find which ones are left, in array form
        scft_1_calcs = scft_array_timeout_check(str(run_path / param['scft_1']['job_dir_name']))

        # initialize SCFT 1 job object
        scft_1_job = BranchedJob(str(co_gans_path / "CO_GANs_SCFT/running/auto_running/scft_multi_template.sh"),
                                param['scft_1']['slurm'] | param['scft_1'] | main_param | {"array": scft_1_calcs},
                                str(run_path / "scft_multi.sh"), True, True)

        # bind the callback function
        scft_1_job.callback = scft_callback

        if param['scft_1']['callback_first']:
            # if enabled, go straight to callback
            scft_1_job.callback(scft_1_job)

        else:
            # init script (no multi)
            scft_1_job.create_script()

            # schedule and wait
            # as this uses the scft_callback function, it will continue rescheduling
            # unfinished calculations with longer times until none are left
            scft_1_job.schedule()
            scft_1_job.wait_for_slurm_end()

        step = write_step(step + 1, run_path / "step", stop_step)

    # Step 6: Collect SCFT step 1 data
    if step == 6:
        # collect csv data
        scft_1_to_csv(run_path)

        # get convergence info
        scft_1_conv(run_path, param)

        step = write_step(step + 1, run_path / "step", stop_step)

    # Step 7: Print SCFT step 1 timing data (DISABLED)
    if step == 7:
        # timing

        logger.warning("SCFT_1_TIME is currently disabled!")
        # scft_1_time(run_path, param)

        step = write_step(step + 1, run_path / "step", stop_step)

    # Step 8: Prepare SCFT step 2
    if step == 8:
        # prepare for scft step 2
        prep_scft_2(run_path, co_gans_path, param)

        step = write_step(step + 1, run_path / "step", stop_step)

    # Step 9: Run SCFT step 2
    if step == 9:
        # use code from print_dirs.py to find which ones are left, in array form
        scft_2_calcs = scft_array_timeout_check(str(run_path / param['scft_2']['job_dir_name']))

        # initialize SCFT 2 job object
        # make a dict for the array from scft_2_calcs
        scft_2_job = BranchedJob(str(co_gans_path / "CO_GANs_SCFT/running/auto_running/scft_multi_2_template.sh"),
                                    param['scft_2']['slurm'] | param['scft_2'] | main_param | {"array": scft_2_calcs},
                                    str(run_path / "scft_multi_2.sh"), True, True)

        # bind the callback function
        scft_2_job.callback = scft_callback

        # init script (no multi)
        scft_2_job.create_script()

        # schedule and wait
        # as this uses the scft_callback function, it will continue rescheduling
        # unfinished calculations with longer times until none are left
        scft_2_job.schedule()
        scft_2_job.wait_for_slurm_end()

        step = write_step(step + 1, run_path / "step", stop_step)

    # Step 10: Collect SCFT step 2 data
    if step == 10:
        # collect csv data
        scft_2_to_csv(run_path)

        # get convergence info
        scft_2_conv(run_path, param)

        step = write_step(step + 1, run_path / "step", stop_step)   

    # Step 11: Print SCFT step 2 timing data (DISABLED)
    if step == 11:
        # timing
        logger.warning("SCFT_2_TIME is currently disabled!")
        # scft_2_time(run_path, param)

        step = write_step(step + 1, run_path / "step", stop_step)

    # Step 12: Find the amount of unique solutions/clusters
    if step == 12:
        unique_soln(run_path)

        step = write_step(step + 1, run_path / "step", stop_step)
        
main()
