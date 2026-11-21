# PAC's OpenProject configuration, run by the deployer's seeder run (`rails runner`)
# after OpenProject's own seeding and migrations. Each step only adds
# or corrects what PAC declares; nothing is deleted. A failing step is reported and
# never stops OpenProject from starting.
%w[ensure_admin ensure_tracker].each do |step|
  load "/run/pac/#{step}.rb"
rescue StandardError => e
  puts "pac: #{step} failed: #{e.class}: #{e.message.lines.first&.strip}"
end
