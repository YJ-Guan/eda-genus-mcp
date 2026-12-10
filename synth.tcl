# The runner prepends the resolved settings to this file for each job.

proc mcp_stage {stage} {
    set tmp [file join $::job_dir progress.tmp]
    set fp [open $tmp w]
    puts $fp $stage
    close $fp
    file rename -force $tmp [file join $::job_dir progress.txt]
    puts "MCP Genus stage: $stage"
    flush stdout
}

proc mcp_note_if_empty {path message} {
    if {![file exists $path] || [file size $path] == 0} {
        set fp [open $path w]
        puts $fp $message
        close $fp
    }
}

proc mcp_metric {key value} {
    set safe [string map [list "\t" " " "\n" " " "\r" " "] $value]
    puts $::metrics "$key\t$safe"
}

proc mcp_timing {name args} {
    set path [file join $::report_dir ${name}.rpt]
    # Genus 21.18 reports setup/max with no mode flag.
    set paths [report_timing {*}$args -max_paths 1 -collection]
    if {$paths eq "" || [sizeof_collection $paths] == 0} {
        mcp_note_if_empty $path "No constrained paths found."
        puts $::metrics "$name\tno_paths"
        return
    }
    report_timing {*}$args -max_paths $::max_paths > $path
    foreach_in_collection first $paths {
        mcp_metric $name [get_db $first .slack]
        foreach {key attribute} {startpoint .launching_point endpoint .capturing_point} {
            if {![catch {get_object_name [get_db $first $attribute]} point]} {
                mcp_metric ${name}_${key} $point
            }
        }
        break
    }
}

proc mcp_timing_group {name from to} {
    if {$from eq "" || $to eq "" || [sizeof_collection $from] == 0 || [sizeof_collection $to] == 0} {
        mcp_note_if_empty [file join $::report_dir ${name}.rpt] "No paths. Startpoint or endpoint collection is empty."
        puts $::metrics "$name\tno_paths"
        return
    }
    mcp_timing $name -from $from -to $to
}

proc mcp_run {} {
    mcp_stage libraries
    set_db max_cpus_per_server $::cpus
    set_db hdl_error_on_blackbox true
    if {$::prefer_library_cells} {
        set_db hdl_resolve_instance_with_libcell true
    }
    set_db syn_generic_effort $::effort
    set_db syn_map_effort $::effort
    set_db syn_opt_effort $::effort
    read_libs $::lib_files

    mcp_stage read_hdl
    lcd $::project_dir
    set_db init_hdl_search_path [linsert $::include_dirs 0 $::project_dir]
    set options [list -language $::language]
    foreach define $::defines { lappend options -define $define }
    if {[llength $::filelists]} {
        foreach filelist $::filelists { read_hdl {*}$options -f $filelist }
    } else {
        read_hdl {*}$options $::rtl
    }

    mcp_stage elaborate
    elaborate $::top
    set unresolved [file join $::report_dir unresolved.rpt]
    check_design -unresolved > $unresolved
    mcp_note_if_empty $unresolved "check_design -unresolved completed with no text output."

    mcp_stage constraints
    foreach sdc $::sdc {
        read_sdc -stop_on_errors $sdc
        if {[info exists ::dc::sdc_failed_commands] && [llength $::dc::sdc_failed_commands]} {
            error "SDC commands failed in $sdc. See the Genus log."
        }
    }
    set clocks [all_clocks]
    set clock_count 0
    if {$clocks ne ""} { set clock_count [sizeof_collection $clocks] }
    if {$::require_clocks && $clock_count == 0} { error "No clocks after reading the SDC files." }
    lcd $::job_dir

    mcp_stage syn_generic
    syn_generic
    mcp_stage syn_map
    syn_map
    mcp_stage syn_opt
    syn_opt

    mcp_stage reports
    set ::metrics [open [file join $::job_dir metrics.tsv] w]
    puts $::metrics "clock_count\t$clock_count"
    if {$clock_count > 0} {
        foreach_in_collection clock [all_clocks] {
            if {![catch {list [get_object_name $clock] [get_db $clock .period]} fields]} {
                lassign $fields name period
                mcp_metric clock:$name $period
            }
        }
    }
    mcp_timing setup
    mcp_note_if_empty [file join $::report_dir hold.rpt] \
        "Hold analysis unavailable in this synthesis flow. Use a min-delay STA report for hold checks."
    puts $::metrics "hold\tunavailable"
    set inputs [all_inputs]
    set outputs [all_outputs]
    set reg_launch [all_registers -clock_pins]
    set reg_capture [all_registers -data_pins]
    mcp_timing_group i2r $inputs $reg_capture
    mcp_timing_group r2r $reg_launch $reg_capture
    mcp_timing_group r2o $reg_launch $outputs
    mcp_timing_group i2o $inputs $outputs
    if {[catch {get_db design:$::top .tns} setup_tns]} {
        puts stderr "MCP Genus: design TNS unavailable: $setup_tns"
    } else {
        puts $::metrics "setup_tns\t$setup_tns"
    }
    close $::metrics

    report_timing_summary > [file join $::report_dir timing_summary.rpt]
    report_area > [file join $::report_dir area.rpt]
    report_gates > [file join $::report_dir gates.rpt]
    report_qor > [file join $::report_dir qor.rpt]
    report_power > [file join $::report_dir power.rpt]
    check_timing_intent -verbose > [file join $::report_dir timing_intent.rpt]
    mcp_note_if_empty [file join $::report_dir timing_intent.rpt] "check_timing_intent completed with no text output."

    mcp_stage outputs
    set netlist [file join $::job_dir outputs mapped.v]
    if {[llength [info commands write_hdl]]} {
        write_hdl > $netlist
    } else {
        write_netlist > $netlist
    }
    write_sdc > [file join $::job_dir outputs mapped.sdc]
}

if {[catch {mcp_run} message options]} {
    puts stderr "MCP Genus error: $message"
    puts stderr [dict get $options -errorinfo]
    exit 1
}
mcp_stage done
exit 0
