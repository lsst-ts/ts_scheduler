# This file is part of ts_scheduler.
#
# Developed for the Vera C. Rubin Observatory Telescope and Site Systems.
# This product includes software developed by the LSST Project
# (https://www.lsst.org).
# See the COPYRIGHT file at the top-level directory of this distribution
# for details of code ownership.
#
# This program is free software: you can redistribute it and/or modify
# it under the terms of the GNU General Public License as published by
# the Free Software Foundation, either version 3 of the License, or
# (at your option) any later version.
#
# This program is distributed in the hope that it will be useful,
# but WITHOUT ANY WARRANTY; without even the implied warranty of
# MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE. See the
# GNU General Public License for more details.
#
# You should have received a copy of the GNU General Public License
# along with this program. If not, see <https://www.gnu.org/licenses/>.

import asyncio
import functools
import importlib
import math
import multiprocessing
import os
import pathlib
import pickle
import typing
from concurrent.futures import ProcessPoolExecutor

import healpy as hp
import numpy as np
import pandas
import yaml
from astropy.time import Time
from lsst.ts.utils import astropy_time_from_tai_unix, index_generator, tai_from_utc
from rubin_scheduler.scheduler.features import Conditions
from rubin_scheduler.scheduler.utils import ObservationArray, TargetoO
from rubin_scheduler.site_models import Almanac, CloudMap
from rubin_scheduler.utils import (
    _angular_separation,
    _approx_altaz2pa,
    _ra_dec2_hpid,
    m5_flat_sed,
    pseudo_parallactic_angle,
)

from ..lfa_client import DreamCloudMap
from ..utils.fbs_utils import SchemaConverter, make_fbs_observation_from_target
from . import Driver, DriverParameters
from .driver_target import DriverTarget
from .feature_scheduler_target import FeatureSchedulerTarget
from .observation import Observation

__all__ = ["FeatureScheduler", "NoSchedulerError", "NoNsideError"]


class NoSchedulerError(Exception):
    """Exception raised when scheduler is not defined in the feature scheduler
    configuration.
    """

    pass


class NoNsideError(Exception):
    """Exception raised when nside is not defined in the feature scheduler
    configuration.
    """

    pass


class FeatureSchedulerParameters(DriverParameters):
    """Feature Scheduler driver parameters."""

    scheduler_config: str = ""
    # Python script with the feature scheduler configuration. It must define
    # a `scheduler` object of the type
    # `lsst.sims.featureScheduler.schedulers.Core_scheduler`.

    force: bool = False
    # Force reloading scheduler? If `False` and scheduler is already configured
    # it will not be overritten.


class FeatureScheduler(Driver):
    """Feature scheduler driver."""

    default_observation_database_name = (
        pathlib.Path.home() / "fbs_observation_database.sql"
    )

    def __init__(
        self, models, raw_telemetry, observing_blocks, parameters=None, log=None
    ):
        self.scheduler = None

        self.nside = None

        self.conditions = None

        self.index_gen = index_generator()

        self.next_observation_mjd = None

        self._desired_obs = None

        self.almanac = Almanac()

        self.seed = 42

        self.script_configuration = dict()

        self.observation_database_name = self.default_observation_database_name

        self.schema_converter = SchemaConverter()

        super().__init__(
            models=models,
            raw_telemetry=raw_telemetry,
            parameters=parameters,
            observing_blocks=observing_blocks,
            log=log,
        )

    def configure_scheduler(self, config=None):
        """This method is responsible for running the scheduler configuration
        and returning the survey topology, which specifies the number, name
        and type of projects running by the scheduler.

        By default it will just return a test survey topology.

        Parameters
        ----------
        config : `types.SimpleNamespace`
            Configuration, as described by ``schema/Scheduler.yaml``

        Returns
        -------
        survey_topology: `lsst.ts.scheduler.kernel.SurveyTopology`

        Raises
        ------
        NoSchedulerError:
            If scheduler configuration does not define `scheduler` attribute.
        NoNsideError:
            If scheduler configuration does not define `nside` attribute.

        """

        self._desired_obs = None
        scheduler_config = self._pre_check_config(config=config)

        if self.scheduler is None:
            self.log.info(
                f"Loading feature based scheduler configuration from: {scheduler_config}."
            )

            scheduler, nside, seed = get_scheduler_configuration(
                scheduler_config=scheduler_config
            )

            self._set_scheduler(scheduler, nside, seed)
        else:
            self.log.warning(
                "Scheduler already loaded, skipping. If you are doing a hot or "
                "warm start of the Scheduler CSC this is a normal condition. Nevertheless, "
                "this is unexpected if you are trying to cold start. "
                "If this is the case, report this condition."
            )

        return self._finish_scheduler_configuration(config=config)

    async def load_scheduler_configuration(self, config=None):
        """This method is responsible for running the scheduler configuration
        and returning the survey topology, which specifies the number, name
        and type of projects running by the scheduler.

        By default it will just return a test survey topology.

        Parameters
        ----------
        config : `types.SimpleNamespace`
            Configuration, as described by ``schema/Scheduler.yaml``

        Returns
        -------
        survey_topology: `lsst.ts.scheduler.kernel.SurveyTopology`

        Raises
        ------
        RuntimeError:
            If `config` does not have a `scheduler_config` attribute or if it
            points to a non-existing file.
        NoSchedulerError:
            If scheduler configuration does not define `scheduler` attribute.
        NoNsideError:
            If scheduler configuration does not define `nside` attribute.

        """

        self._desired_obs = None
        scheduler_config = self._pre_check_config(config=config)

        if self.scheduler is None:
            self.log.info(
                f"Loading feature based scheduler configuration from: {scheduler_config}."
            )

            _get_scheduler_configuration = functools.partial(
                get_scheduler_configuration, scheduler_config=scheduler_config
            )
            loop = asyncio.get_running_loop()
            # Do not use fork (default on Linux for Python < 3.14). The child
            # process deadlocks if OpenMP (e.g. used by healpy) was already
            # used in this process.
            with ProcessPoolExecutor(
                mp_context=multiprocessing.get_context("spawn")
            ) as executor:
                scheduler, nside, seed = await loop.run_in_executor(
                    executor, _get_scheduler_configuration
                )
            self._set_scheduler(scheduler, nside, seed)
        else:
            self.log.warning(
                "Scheduler already loaded, skipping. If you are doing a hot or "
                "warm start of the Scheduler CSC this is a normal condition. Nevertheless, "
                "this is unexpected if you are trying to cold start. "
                "If this is the case, report this condition."
            )
        return self._finish_scheduler_configuration(config=config)

    def cold_start(self, observations: typing.List[DriverTarget]) -> None:
        """Rebuilds the internal state of the scheduler from a list of
        Targets.

        Parameters
        ----------
        observations : `list` of `DriverTarget`
        """
        for observation in observations:
            self.scheduler.add_observation(observation)

    def parse_observation_database(self, filename: str) -> None:
        """Parse an observation database into a list of observations.

        Parameters
        ----------
        filename : `str`

        Returns
        -------
        observations : `list` of `DriverTarget`
        """

        fbs_observations = self.schema_converter.opsim2obs(filename=filename)
        observations = []
        failed_observations = 0
        for fbs_observation in fbs_observations:
            try:
                observation = np.array(fbs_observation, ndmin=1)
                observing_block = self.get_survey_observing_block(
                    self._get_survey_name_from_observation(observation)
                )

                target = FeatureSchedulerTarget(
                    observing_block=observing_block,
                    observation=observation,
                    log=self.log,
                    **self.script_configuration,
                )

                observations.append(target)
            except Exception:
                failed_observations += 1

        if failed_observations > 0:
            self.log.warning(
                f"Failed to parse {failed_observations} of {len(fbs_observations)}."
            )

        return observations

    def update_conditions(self):
        """Update conditions on the scheduler."""

        super().update_conditions()

        self._format_conditions()

        # Update conditions on the scheduler
        self.scheduler.update_conditions(self.conditions)

        # Set time for next observation based on the current time on the
        # observatory model, which accounts for current observations on the
        # queue.
        self.next_observation_mjd = self.models["observatory_model"].dateprofile.mjd

    def select_next_target(self) -> FeatureSchedulerTarget:
        """Pick a target and return it as a target object.

        Returns
        -------
        Target

        """

        if self.next_observation_mjd is None:
            raise RuntimeError(
                "Time for next observation not set. Call `update_conditions` before requesting a target."
            )

        desired_obs = (
            self.scheduler.request_observation(mjd=self.next_observation_mjd)
            if self._desired_obs is None
            else self._desired_obs
        )

        return self._handle_desired_observation(desired_observation=desired_obs)

    def select_next_targets(self) -> list[FeatureSchedulerTarget]:
        """Pick a target and return it as a list of target objects.

        Instead of requesting a single target like `select_next_target`, this
        method will inquire the scheduling algorithm for a list of potential
        next targets.

        Returns
        -------
        desired_observations: `list`[`FeatureSchedulerTarget`]
            List of desired observations.
        """
        if self.next_observation_mjd is None:
            raise RuntimeError(
                "Time for next observation not set. "
                "Call `update_conditions` before requesting a target."
            )

        observations = self.scheduler.request_observation(
            mjd=self.next_observation_mjd, whole_queue=True
        )

        if observations is None:
            return None

        desired_observations = []
        for observation in observations:
            desired_observations.append(
                self._handle_desired_observation(desired_observation=observation)
            )

            if self._desired_obs is not None:
                desired_observations.append(
                    self._get_validated_target_from_observation(self._desired_obs)
                )
                self._desired_obs = None

        return desired_observations

    def _handle_desired_observation(self, desired_observation):
        """Handler desired observation.

        Parameters
        ----------
        desired_observation : `np.array`
            Feature based scheduler observation.

        Returns
        -------
        desired_target : `Target`
            Desired target.
        """

        desired_target = None

        if desired_observation is not None:
            desired_target = self._get_validated_target_from_observation(
                observation=desired_observation
            )

            if desired_target is None:
                self._desired_obs = None
                return None
            elif self._check_need_cwfs(desired_target):
                self.log.debug(f"Scheduling cwfs observation before {desired_target}.")
                self._desired_obs = desired_observation
                return self._get_cwfs_target_for_observation(desired_observation)
            else:
                self._desired_obs = None
                return desired_target
        else:
            return desired_target

    def _get_validated_target_from_observation(self, observation):
        """Validate a feature based scheduler observation and convert it to a
        Target.

        Parameters
        ----------
        desired_observation : `np.array`
            Feature based scheduler observation.

        Returns
        -------
        Target
        """

        observing_block = self.get_survey_observing_block(
            self._get_survey_name_from_observation(observation)
        )

        target = FeatureSchedulerTarget(
            observing_block=observing_block,
            observation=observation,
            log=self.log,
        )

        slew_time, error = self.models["observatory_model"].get_slew_delay(target)

        if error > 0:
            observatory_state = self.models["observatory_model"].current_state
            self.log.error(
                f"Error[{error}]: Cannot slew to target @ ra={target.ra}, dec={target.dec}.\n"
                f"target={target}.\n"
                f"{observation=}.\n"
                f"Observatory State:{observatory_state}.\n"
            )
            self.scheduler.flush_queue()
            return None
        else:
            target.slewtime = slew_time

            target.observation["mjd"] = (
                self.conditions.mjd + slew_time / 60.0 / 60.0 / 24.0
            )
            target.observation["night"] = self.conditions.night
            target.observation["slewtime"] = slew_time

            hpid = _ra_dec2_hpid(self.nside, target.ra_rad, target.dec_rad)

            effective_filter_name = target.filter
            if effective_filter_name not in self.conditions.skybrightness:
                for filter_name in self.conditions.skybrightness:
                    if filter_name in effective_filter_name:
                        self.log.debug(
                            f"Using effective filter name {filter_name} instead of {effective_filter_name}."
                        )
                        effective_filter_name = filter_name
                        break
                else:
                    available_filters = list(self.conditions.skybrightness.keys())
                    mid_range = int(len(available_filters) / 2)
                    effective_filter_name = available_filters[mid_range]
                    self.log.warning(
                        f"Could not find effective filter name for {target.filter} in {available_filters},"
                        f"using mid range {effective_filter_name}."
                    )

            target.observation["skybrightness"] = self.conditions.skybrightness[
                effective_filter_name
            ][hpid]
            target.observation["FWHMeff"] = self.conditions.fwhm_eff[
                effective_filter_name
            ][hpid]
            target.observation["airmass"] = self.conditions.airmass[hpid]
            target.observation["alt"] = target.alt_rad
            target.observation["az"] = target.az_rad
            target.observation["clouds"] = self.conditions.bulk_cloud

            self._fill_observation_metadata(
                target=target, band=effective_filter_name, hpid=hpid
            )

            target.slewtime = slew_time
            target.airmass = target.observation["airmass"][0]
            target.sky_brightness = target.observation["skybrightness"][0]

            return target

    def _fill_observation_metadata(
        self, target: FeatureSchedulerTarget, band: str, hpid: int
    ) -> None:
        """Fill the observation fields the scheduler does not set itself.

        The scheduler reads back the information in the observations it is
        given, and an unset field is indistinguishable from a real value of
        zero. For instance, StrictBandBasisFunction uses the altitude of the
        sun and moon to find twilight and moon rise/set transitions, and
        NGoodSeeingBasisFunction uses the five sigma depth to determine if a
        visit is good. This is the counterpart of
        ``ModelObservatory.observation_add_data`` in rubin_scheduler, which
        does the same for simulations.

        This must be called after the slew time, seeing, sky brightness and
        airmass are set in the observation and after computing the slew to
        the target, which sets the target position.

        Parameters
        ----------
        target : `FeatureSchedulerTarget`
            Target with the observation to fill.
        band : `str`
            Name of the band to use when computing the depth.
        hpid : `int`
            Id of the healpix with the center of the observation.
        """
        observation = target.observation
        observatory_model = self.models["observatory_model"]

        # The target id is unique, which is what is required of the ID. It is
        # also how it is defined for observations loaded from the EFD.
        observation["ID"] = target.targetid

        # Sun and moon.
        observation["sunAlt"] = self.conditions.sun_alt
        observation["sunAz"] = self.conditions.sun_az
        observation["sunRA"] = self.conditions.sun_ra
        observation["sunDec"] = self.conditions.sun_dec
        observation["moonAlt"] = self.conditions.moon_alt
        observation["moonAz"] = self.conditions.moon_az
        observation["moonRA"] = self.conditions.moon_ra
        observation["moonDec"] = self.conditions.moon_dec
        observation["moonPhase"] = self.conditions.moon_phase
        observation["moonDist"] = _angular_separation(
            target.ra_rad,
            target.dec_rad,
            self.conditions.moon_ra,
            self.conditions.moon_dec,
        )
        observation["solarElong"] = _angular_separation(
            target.ra_rad,
            target.dec_rad,
            self.conditions.sun_ra,
            self.conditions.sun_dec,
        )

        # Telescope position and timing.
        observation["lmst"] = self.conditions.lmst
        observation["cummTelAz"] = target.telaz_rad
        observation["slewdist"] = _angular_separation(
            observatory_model.current_state.az_rad,
            observatory_model.current_state.alt_rad,
            target.az_rad,
            target.alt_rad,
        )
        observation["visittime"] = (
            sum(target.exp_times)
            + target.num_exp * observatory_model.params.shuttertime
            + max(target.num_exp - 1, 0) * observatory_model.params.readouttime
        )
        observation["pa"] = _approx_altaz2pa(
            target.alt_rad, target.az_rad, self.conditions.site.latitude_rad
        )
        pseudo_pa, _, _ = pseudo_parallactic_angle(
            target.ra,
            target.dec,
            observation["mjd"][0],
            lon=self.conditions.site.longitude,
            lat=self.conditions.site.latitude,
            height=self.conditions.site.height,
        )
        observation["pseudo_pa"] = np.radians(pseudo_pa)

        # Image quality and depth.
        observation["FWHM_500"] = self.raw_telemetry.get("seeing", np.nan)
        observation["FWHM_geometric"] = self.models["seeing"].fwhm_eff_to_fwhm_geom(
            observation["FWHMeff"]
        )
        observation["cloud_extinction"] = self._get_cloud_extinction(hpid)
        observation["fivesigmadepth"] = (
            m5_flat_sed(
                band,
                observation["skybrightness"],
                observation["FWHMeff"],
                observation["exptime"] / observation["nexp"],
                observation["airmass"],
                nexp=observation["nexp"],
            )
            - observation["cloud_extinction"]
        )

    def _get_cloud_extinction(self, hpid: int) -> float:
        """Get the current cloud extinction at a position in the sky.

        Parameters
        ----------
        hpid : `int`
            Id of the healpix to get the extinction for.

        Returns
        -------
        `float`
            Cloud extinction (in magnitudes). Zero if there is no recent
            cloud map. If the map has no data at the position, the median
            of the sky above the horizon.
        """
        if self.conditions.cloud_maps is None:
            return 0.0

        # Depending on the version of rubin_scheduler this can be a scalar if
        # there is no recent map.
        extinction = np.broadcast_to(
            self.conditions.cloud_maps.extinction_closest(self.conditions.mjd),
            self.conditions.ra.shape,
        )

        if np.isfinite(extinction[hpid]):
            return float(extinction[hpid])

        valid = np.isfinite(extinction) & (self.conditions.alt > 0.0)

        return float(np.median(extinction[valid])) if valid.any() else 0.0

    def _check_need_cwfs(self, target):
        """Check if the target needs curvature wavefront sensing (cwfs).

        Parameters
        ----------
        target : `Target`
            Target to check if cwfs is required.

        Returns
        -------
        `bool`
            `True` if cwfs is needed.
        """

        try:
            self.assert_survey_observing_script(self.parameters.cwfs_block_name)
        except AssertionError:
            self.log.debug("CWFS survey not configured.")
            return False

        if target.observation["note"][0] == self.parameters.cwfs_block_name:
            self.log.debug("Scheduled target already cwfs.")
            return False

        current_telescope_elevation = self.models[
            "observatory_model"
        ].current_state.alt_rad

        target_elevation = target.observation["alt"][0]

        delta_elevation = np.abs(current_telescope_elevation - target_elevation)
        delta_elevation_limit = self.models[
            "observatory_model"
        ].params.optics_cl_altlimit[1]

        if delta_elevation >= delta_elevation_limit:
            self.log.debug(
                f"Change in elevation ({math.degrees(delta_elevation):0.2f} deg) larger "
                f"than threshold ({math.degrees(delta_elevation_limit):0.2f} deg). "
                "Scheduling CWFS."
            )
            return True
        else:
            return False

    def _get_cwfs_target_for_observation(self, observation):
        """Return a target for cwfs suitable for the input target.

        Parameters
        ----------
        observation : `np.array`

        Returns
        -------
        `Target`
            Validated target for CWFS.
        """
        self.assert_survey_observing_script(self.parameters.cwfs_block_name)

        cwfs_observation = observation.copy()
        cwfs_observation["note"][0] = self.parameters.cwfs_block_name

        self.log.debug(f"Get cwfs target for: {observation}.")

        return self._get_validated_target_from_observation(observation=cwfs_observation)

    def register_observed_target(self, target: DriverTarget) -> Observation:
        """Validates observation and returns a list of successfully completed
        observations.

        Add target observation to the feature based scheduler.

        Parameters
        ----------
        observation : `list` of `Target`
            Python list of Targets observed.

        Returns
        -------
        Observation
        """

        observation = (
            target.observation[0]
            if hasattr(target, "observation")
            else make_fbs_observation_from_target(target)
        )

        self.scheduler.add_observation(observation)

        return super().register_observed_target(target)

    def register_observation(self, target: DriverTarget) -> None:
        """Register observation.

        Write the target observation into the observation database.

        Targets that were not produced by the feature based scheduler, e.g.
        blocks added by users, have no observation and are ignored.

        Parameters
        ----------
        target : `DriverTarget`
            Target to register.
        """

        if not isinstance(target, FeatureSchedulerTarget):
            self.log.debug(
                f"Target {target!s} was not produced by the feature based scheduler. "
                "Not registering observation."
            )
            return

        self.schema_converter.obs2opsim(
            target.observation,
            filename=self.observation_database_name.as_posix(),
        )

        return super().register_observation(target)

    def playback_observations_from_db(self, filename):
        """Load observations from a database and playback.

        Parameters
        ----------
        filename : `str`
            Path to the observations database.
        """

        fbs_observations = self.schema_converter.opsim2obs(filename=filename)
        self.scheduler.add_observations_array(fbs_observations)

    def load(self, config):
        """Load a new set of targets."""

        self.reset_from_state(config)

    def _format_conditions(self):
        """Format telemetry and observatory conditions for the feature
        scheduler.

        Returns
        -------
        conditions : `lsst.sims.featureScheduler.features.Conditions`

        """

        self.conditions.mjd = self.models["observatory_model"].dateprofile.mjd

        self.models["sky"].date_profile.update(
            self.models["observatory_model"].dateprofile.timestamp
        )

        self.log.trace(f"Format conditions. mjd={self.conditions.mjd}")

        almanac_indx = self.almanac.mjd_indx(self.conditions.mjd)

        # Clouds. Just the raw value
        self.conditions.bulk_cloud = self.raw_telemetry.get("bulk_cloud", np.nan)

        # Wind speed and direction
        self.conditions.wind_speed = self.raw_telemetry.get("wind_speed", np.nan)
        self.conditions.wind_direction = self.raw_telemetry.get(
            "wind_direction", np.nan
        )

        # use conditions object itself to get aprox altitude of each healpx
        # These are in radians.
        alts = self.conditions.alt
        azs = self.conditions.az

        good = np.where(
            alts > self.models["observatory_model"].params.telalt_minpos_rad
        )

        # Seeing measurement
        FWHM_500 = self.raw_telemetry.get("seeing", np.nan)

        # Use the model to get the seeing at this time and airmasses.
        seeing_dict = self.models["seeing"](FWHM_500, self.conditions.airmass[good])
        fwhm_eff = seeing_dict["fwhmEff"]
        for i, key in enumerate(self.models["seeing"].band_list):
            _fwhm_eff = np.empty(hp.nside2npix(self.conditions.nside))
            _fwhm_eff.fill(np.nan)
            _fwhm_eff[good] = fwhm_eff[i, :]
            self.conditions.fwhm_eff[key] = _fwhm_eff

        # sky brightness
        self.conditions.skybrightness = self.models[
            "sky"
        ].sky_brightness_pre.return_mags(
            self.conditions.mjd,
        )

        self.conditions.mounted_bands = self.models["observatory_state"].mountedfilters
        # Use observatory_model current state because some target in the queue
        # may as well change the current filter, and this is not captured by
        # observatory_state which actually reflects the current observatory
        # state
        self.conditions.current_band = self.models[
            "observatory_model"
        ].current_state.filter

        # Compute the slewtimes
        slewtimes = np.empty(alts.size, dtype=float)
        slewtimes.fill(np.nan)

        slewtimes[good] = self.models["observatory_model"].get_approximate_slew_delay(
            alt_rad=alts[good],
            az_rad=azs[good],
            goal_filter=self.models["observatory_model"].current_state.filter,
            lax_dome=True,
        )

        self.conditions.slewtime = slewtimes

        # Let's get the sun and moon
        sun_moon_info = self.models["sky"].get_moon_sun_info(
            np.array([0.0]), np.array([0.0])
        )

        # self.almanac.get_sun_moon_positions(self.mjd)
        # convert these to scalars
        for key in sun_moon_info:
            sun_moon_info[key] = sun_moon_info[key].max()

        self.conditions.moon_phase = sun_moon_info["moonPhase"]
        self.conditions.moon_alt = sun_moon_info["moonAlt"]
        self.conditions.moon_az = sun_moon_info["moonAz"]
        self.conditions.moon_ra = sun_moon_info["moonRA"]
        self.conditions.moon_dec = sun_moon_info["moonDec"]
        self.conditions.sun_alt = sun_moon_info["sunAlt"]
        self.conditions.sun_az = sun_moon_info["sunAz"]
        self.conditions.sun_ra = sun_moon_info["sunRA"]
        self.conditions.sun_dec = sun_moon_info["sunDec"]

        # Again using observatory_model for information as it will account for
        # any observation in the queue.
        self.conditions.lmst = (
            self.models["observatory_model"].dateprofile.lst_rad * 12.0 / np.pi % 24.0
        )

        self.conditions.tel_ra = self.models["observatory_model"].current_state.ra_rad
        self.conditions.tel_dec = self.models["observatory_model"].current_state.dec_rad
        self.conditions.tel_alt = self.models["observatory_model"].current_state.alt_rad
        self.conditions.tel_az = self.models["observatory_model"].current_state.az_rad

        self.conditions.rot_tel_pos = self.models[
            "observatory_model"
        ].current_state.rot_rad
        self.conditions.cumulative_azimuth_rad = self.models[
            "observatory_model"
        ].current_state.telaz_rad

        # Add in the almanac information
        self.conditions.sunset = self.almanac.sunsets["sunset"][almanac_indx]
        self.conditions.sun_0_setting = Time(
            self.current_sunset,
            format="unix",
            scale="utc",
        ).mjd
        self.conditions.sun_n12_setting = self.almanac.sunsets["sun_n12_setting"][
            almanac_indx
        ]
        self.conditions.sun_n18_setting = self.almanac.sunsets["sun_n18_setting"][
            almanac_indx
        ]
        self.conditions.sun_n18_rising = self.almanac.sunsets["sun_n18_rising"][
            almanac_indx
        ]
        self.conditions.sun_n12_rising = self.almanac.sunsets["sun_n12_rising"][
            almanac_indx
        ]
        self.conditions.sun_0_rising = Time(
            self.current_sunrise,
            format="unix",
            scale="utc",
        ).mjd

        self.conditions.sunrise = self.almanac.sunsets["sunrise"][almanac_indx]
        self.conditions.moonrise = self.almanac.sunsets["moonrise"][almanac_indx]
        self.conditions.moonset = self.almanac.sunsets["moonset"][almanac_indx]

        # Telescope limits
        self.conditions.tel_az_limits = [
            self.models["observatory_model"].params.telaz_minpos_rad,
            self.models["observatory_model"].params.telaz_maxpos_rad,
        ]

        self.conditions.tel_alt_limits = [
            self.models["observatory_model"].params.telalt_minpos_rad,
            self.models["observatory_model"].params.telalt_maxpos_rad,
        ]

        # Sky limits provides a way to mask specific regions of the sky.
        # This is a list of regions (not necessarily contiguous) to
        # avoid. We currently don't have a way to specify these so
        # will leave them as None for now.
        self.conditions.sky_alt_limits = None
        self.conditions.sky_az_limits = None

        # TODO (DM-46403): Add AltAz limit pad configuration to the
        # observatory model.
        # We don't have this as part of the observatory model
        # module. Will hardcode it for now but should see
        # about incorporating it.
        self.conditions.altaz_limit_pad = np.radians(2.0)

        # Planet positions from almanac
        self.conditions.planet_positions = self.almanac.get_planet_positions(
            self.conditions.mjd
        )

        if "too_alerts" in self.raw_telemetry:
            self.log.debug("Passing ToO alerts.")

            targets_of_opportunity = []

            for too in self.raw_telemetry["too_alerts"]:
                ra_rad_center = float(np.mean(self.conditions.ra[too.reward_map]))
                dec_rad_center = float(np.mean(self.conditions.dec[too.reward_map]))
                targets_of_opportunity.append(
                    TargetoO(
                        tooid=too.source,
                        ra_rad_center=ra_rad_center,
                        dec_rad_center=dec_rad_center,
                        footprint=too.reward_map,
                        mjd_start=float(
                            astropy_time_from_tai_unix(
                                tai_from_utc(too.event_trigger_timestamp, "isot")
                            ).value
                        ),
                        too_type=too.alert_type,
                    )
                )

            self.conditions.targets_of_opportunity = targets_of_opportunity

        if "lfa_data" in self.raw_telemetry:
            if self.conditions.cloud_maps is None:

                self.conditions.cloud_maps = CloudMap(
                    nside_out=self.nside,
                )

            for data in self.raw_telemetry["lfa_data"]:
                if isinstance(data, DreamCloudMap) and data.mjd > (
                    max(self.conditions.cloud_maps.mjds)
                    if self.conditions.cloud_maps.mjds
                    else 0
                ):
                    self.conditions.cloud_maps.add_frame(
                        input_cloud_extinction=data.clouds,
                        mjd=data.mjd,
                        nested=True,
                    )

    def save_state(self, targets_queue=None):
        """Save the current state of the scheduling algorithm to a file.

        Parameters
        ----------
        targets_queue : `list`[`DriverTarget`] | None
            List of targets already queued or pulled from the scheduler.
            Targets that were not produced by the feature based scheduler,
            e.g. blocks added by users, have no observation and are not saved.

        Returns
        -------
        filename : `str`
            Name of the file with the state.
        """

        now = Time.now().to_value("isot")
        filename = f"fbs_scheduler_{now}.p"

        fbs_targets = [
            target
            for target in (targets_queue if targets_queue is not None else [])
            if isinstance(target, FeatureSchedulerTarget)
        ]

        observations = ObservationArray(n=len(fbs_targets))

        for i, target in enumerate(fbs_targets):
            observations[i] = target.observation

        with open(filename, "wb") as fp:
            pickle.dump(
                [
                    self.scheduler,
                    self.conditions,
                    observations,
                ],
                fp,
            )

        return filename

    def reset_from_state(self, filename):
        """Load the state from a file.

        Parameters
        ----------
        filename : `str`
            Name of the file with the state.
        """
        # Reset random number generator
        np.random.seed(self.seed)
        with open(filename, "rb") as fp:
            self.scheduler, _, _ = pickle.load(fp)

    def _get_survey_name_from_observation(self, observation):
        """Get the survey name for the feature scheduler observation.

        Parameters
        ----------
        observation : `numpy.ndarray`
            Feature based scheduler observation.

        Returns
        -------
        survey_name : `str`
            Survey name parsed from observation
        """
        survey_name = observation["science_program"][0]
        if not survey_name:
            raise RuntimeError(f"Survey name not set for {observation=}.")

        return survey_name

    def _get_driver_target_from_observation_data_frame(
        self, observation_data_frame: typing.Tuple[pandas.Timestamp, pandas.Series]
    ) -> FeatureSchedulerTarget:
        """Convert an observation data frame into a FeatureSchedulerTarget.

        Override super class method to deal with Feature Scheduler Target
        custom requirements.

        Parameters
        ----------
        observation_data_frame :
                `typing.Tuple` [`pandas.Timestamp`, `pandas.Series`]
            An observation data frame.

        Returns
        -------
        target : `FeatureSchedulerTarget`
            Feature scheduler target.
        """

        fbs_observation = self._get_fbs_observation_from_observation_data_frame(
            observation_data_frame
        )

        observing_block = self.get_survey_observing_block(
            self._get_survey_name_from_observation(fbs_observation)
        )

        target = FeatureSchedulerTarget(
            observing_block=observing_block,
            observation=np.array(fbs_observation, ndmin=1),
            log=self.log,
        )

        return target

    def _get_fbs_observation_from_observation_data_frame(
        self, observation_data_frame: typing.Tuple[pandas.Timestamp, pandas.Series]
    ) -> np.ndarray:
        """Convert observation pandas data fram to an fbs observation.

        Parameters
        ----------
        observation_data_frame :
                `typing.Tuple` [`pandas.Timestamp`, `pandas.Series`]
            An observation data frame.

        Returns
        -------
        fbs_observation : `np.ndarray`
            Feature scheduler observation.
        """
        fbs_observation = ObservationArray(n=1)

        for key in self.fbs_observation_named_parameter_map():
            fbs_observation[key] = observation_data_frame[1][
                self.fbs_observation_named_parameter_map()[key]
            ]

        additional_information = yaml.safe_load(
            observation_data_frame[1]["additionalInformation"]
        )

        for name in fbs_observation.dtype.names:
            if name not in self.fbs_observation_named_parameter_map():
                fbs_observation[name] = additional_information[name]

        return fbs_observation

    @staticmethod
    def fbs_observation_named_parameter_map() -> typing.Dict[str, str]:
        """Return the mapping between feature scheduler observation parameter
        keywords and the `Observation` parameter name keywords

        Returns
        -------
        `dict`
            Mapping between fbs observations keywords and `Observation`
            keywords.
        """
        return dict(
            ID="targetId",
            RA="ra",
            dec="decl",
            mjd="mjd",
            exptime="exptime",
            filter="filter",
            rotSkyPos="rotSkyPos",
            nexp="nexp",
        )

    def _pre_check_config(self, config):
        """Run a pre-check on the input configuration.

        Parameters
        ----------
        config : `types.SimpleNamespace`
            Configuration, as described by ``schema/Scheduler.yaml``

        Returns
        -------
        scheduler_config : `str`
            The path to the scheduler configuration, validated to
            exist.

        Raises
        ------
        RuntimeError:
            If `config` does not have a `scheduler_config` attribute or if it
            points to a non-existing file.
        """

        if not hasattr(config, "feature_scheduler_driver_configuration"):
            raise RuntimeError("No driver configuration section defined.")
        elif "scheduler_config" not in config.feature_scheduler_driver_configuration:
            raise RuntimeError("No feature scheduler configuration defined.")
        elif not os.path.exists(
            scheduler_config := config.feature_scheduler_driver_configuration[
                "scheduler_config"
            ]
        ):
            raise RuntimeError(
                f"Feature scheduler configuration file {scheduler_config} not found."
            )

        return scheduler_config

    def _set_scheduler(self, scheduler, nside, seed):
        """Set the scheduler information.

        Parameters
        ----------
        scheduler : `Core_scheduler`
            The FBS core scheduler object.
        nside : `int`
            The nside, map resolotion, used for the FBS.
        seed : `int`
            Random seed to use for the FBS.
        """

        if seed is None:
            self.log.warning(
                "Feature Based Scheduler configuration does not specify a random seed. "
                f"Assuming seed={self.seed}."
            )
        else:
            self.seed = seed
        np.random.seed(self.seed)

        self.nside = nside
        self.scheduler = scheduler
        self.conditions = Conditions(nside=self.nside)
        self.conditions.cloud_maps = CloudMap(
            nside_out=self.nside,
        )

        self.conditions.fwhm_eff = dict(
            [
                (key, np.empty(hp.nside2npix(self.nside), dtype=float))
                for key in self.models["seeing"].band_list
            ]
        )

    def _finish_scheduler_configuration(self, config):
        """Finish the scheduler configuration.

        Parameters
        ----------
        config : `types.SimpleNamespace`
            Configuration, as described by ``schema/Scheduler.yaml``

        Returns
        -------
        survey_topology: `lsst.ts.scheduler.kernel.SurveyTopology`
        """

        if "observation_database_name" in config.feature_scheduler_driver_configuration:
            self.observation_database_name = pathlib.Path(
                config.feature_scheduler_driver_configuration[
                    "observation_database_name"
                ]
            )
            self.log.debug(f"Observation database: {self.observation_database_name}")
        else:
            self.log.warning(
                "Observation database name not defined in driver configuration. "
                f"Using default: {self.observation_database_name}. "
                "This database is used for warm start the scheduler, you might "
                "want to define a destination with persistent storage."
            )

        survey_topology = super().configure_scheduler(config)

        # self.scheduler.survey_lists is a list of lists with different surveys
        survey_names = [
            survey.survey_name
            for survey_list in self.scheduler.survey_lists
            for survey in survey_list
        ]

        survey_topology.num_general_props = len(survey_names)
        survey_topology.general_propos = survey_names
        survey_topology.num_seq_props = 0
        survey_topology.sequence_propos = []

        return survey_topology


def get_scheduler_configuration(scheduler_config):

    spec = importlib.util.spec_from_file_location("config", scheduler_config)
    conf = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(conf)

    if not hasattr(conf, "scheduler"):
        raise NoSchedulerError("No scheduler defined in configuration file.")

    if not hasattr(conf, "nside"):
        raise NoNsideError("No nside defined in configuration file.")

    return conf.scheduler, conf.nside, getattr(conf, "seed", None)
